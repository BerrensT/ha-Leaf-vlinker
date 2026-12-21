"""Minimal ELM327-over-BLE client (works with vLinker MC+/FS, LeLink, Veepeak ...)."""

from __future__ import annotations

import asyncio
import logging
from typing import Any

from bleak import BleakClient
from bleak.backends.characteristic import BleakGATTCharacteristic
from bleak.backends.device import BLEDevice
from bleak_retry_connector import BleakClientWithServiceCache, establish_connection

from .leaf import LeafRequest, decode_reply, payload_from_lines

_LOGGER = logging.getLogger(__name__)

# (service, notify char, write char) seen on common ELM327 BLE dongles.
KNOWN_GATT = (
    # Vgate vLinker / iCar Pro BLE
    (
        "e7810a71-73ae-499d-8c15-faa9aef0c3f2",
        "bef8d6c9-9c21-4c9e-b632-bd58c1009f9f",
        "bef8d6c9-9c21-4c9e-b632-bd58c1009f9f",
    ),
    ("0000fff0-0000-1000-8000-00805f9b34fb", "0000fff1-0000-1000-8000-00805f9b34fb", "0000fff2-0000-1000-8000-00805f9b34fb"),
    ("0000ffe0-0000-1000-8000-00805f9b34fb", "0000ffe1-0000-1000-8000-00805f9b34fb", "0000ffe1-0000-1000-8000-00805f9b34fb"),
    ("000018f0-0000-1000-8000-00805f9b34fb", "00002af0-0000-1000-8000-00805f9b34fb", "00002af1-0000-1000-8000-00805f9b34fb"),
)

PROMPT = ">"
ERRORS = ("NO DATA", "CAN ERROR", "BUS ERROR", "BUS INIT", "STOPPED", "UNABLE TO CONNECT", "FB ERROR", "DATA ERROR")


class ElmError(Exception):
    """ELM327 communication problem."""


class ElmNoData(ElmError):
    """The car did not answer (asleep or ECU not present)."""


class ElmBle:
    """Talks ELM327 AT/OBD over a BLE UART characteristic pair."""

    def __init__(self, device: BLEDevice) -> None:
        self._device = device
        self._client: BleakClient | None = None
        self._notify: BleakGATTCharacteristic | None = None
        self._write: BleakGATTCharacteristic | None = None
        self._buffer = ""
        self._prompt = asyncio.Event()
        self._lock = asyncio.Lock()
        self._header: str | None = None
        self.gatt_info: dict[str, Any] = {}

    @property
    def connected(self) -> bool:
        return self._client is not None and self._client.is_connected

    # ------------------------------------------------------------ connection
    async def connect(self) -> None:
        self._client = await establish_connection(
            BleakClientWithServiceCache,
            self._device,
            self._device.name or self._device.address,
            max_attempts=3,
        )
        self._find_characteristics()
        assert self._notify is not None
        await self._client.start_notify(self._notify, self._on_notify)
        await self._init_elm()

    async def disconnect(self) -> None:
        client, self._client = self._client, None
        self._header = None
        if client is None:
            return
        try:
            await client.disconnect()
        except Exception:  # noqa: BLE001
            _LOGGER.debug("Disconnect failed", exc_info=True)

    def _find_characteristics(self) -> None:
        assert self._client is not None
        services = self._client.services
        for svc_uuid, n_uuid, w_uuid in KNOWN_GATT:
            svc = services.get_service(svc_uuid)
            if svc is None:
                continue
            n = svc.get_characteristic(n_uuid)
            w = svc.get_characteristic(w_uuid)
            if n is not None and w is not None:
                self._notify, self._write = n, w
                break
        else:
            # generic: first service that has a notify and a write characteristic
            for svc in services:
                notif = [c for c in svc.characteristics if {"notify", "indicate"} & set(c.properties)]
                write = [
                    c for c in svc.characteristics if {"write", "write-without-response"} & set(c.properties)
                ]
                if notif and write and not svc.uuid.startswith("00001800") and not svc.uuid.startswith("00001801"):
                    self._notify, self._write = notif[0], write[0]
                    break
        if self._notify is None or self._write is None:
            raise ElmError("No ELM327 UART characteristic found")
        self.gatt_info = {"notify": self._notify.uuid, "write": self._write.uuid}
        _LOGGER.debug("Using GATT %s", self.gatt_info)

    def _on_notify(self, _char: BleakGATTCharacteristic, data: bytearray) -> None:
        self._buffer += data.decode("ascii", errors="ignore").replace("\x00", "")
        if PROMPT in self._buffer:
            self._prompt.set()

    # -------------------------------------------------------------- commands
    async def command(self, cmd: str, timeout: float = 5.0) -> list[str]:
        """Send one command and return the non-empty answer lines."""
        if not self.connected or self._write is None:
            raise ElmError("not connected")
        async with self._lock:
            self._buffer = ""
            self._prompt.clear()
            data = (cmd + "\r").encode("ascii")
            response = "write-without-response" not in self._write.properties
            for i in range(0, len(data), 20):
                await self._client.write_gatt_char(self._write, data[i : i + 20], response=response)
            try:
                await asyncio.wait_for(self._prompt.wait(), timeout)
            except TimeoutError as err:
                raise ElmError(f"timeout on {cmd!r}: {self._buffer!r}") from err
            text = self._buffer.split(PROMPT)[0]
        lines = [ln.strip() for ln in text.replace("\n", "\r").split("\r") if ln.strip()]
        # drop an echo if ATE0 is not active yet
        if lines and lines[0].replace(" ", "").upper() == cmd.replace(" ", "").upper():
            lines = lines[1:]
        return lines

    async def _at(self, cmd: str, timeout: float = 3.0) -> list[str]:
        lines = await self.command(cmd, timeout)
        if any(ln == "?" for ln in lines):
            raise ElmError(f"{cmd} not supported: {lines}")
        return lines

    async def _init_elm(self) -> None:
        await self.command("ATZ", timeout=4.0)
        await asyncio.sleep(0.5)
        for cmd in ("ATE0", "ATL0", "ATS0", "ATH1", "ATSP6", "ATCAF1", "ATAT1", "ATST32"):
            await self._at(cmd)
        info = await self.command("ATI")
        self.gatt_info["elm"] = " ".join(info)

    async def read_voltage(self) -> float | None:
        """Voltage at the OBD port measured by the dongle itself (no CAN traffic)."""
        lines = await self.command("ATRV")
        for ln in lines:
            try:
                return float(ln.upper().rstrip("V"))
            except ValueError:
                continue
        return None

    async def _set_target(self, tx: str, rx: str) -> None:
        if self._header == tx:
            return
        for cmd in (f"ATSH{tx}", f"ATFCSH{tx}", "ATFCSD300000", "ATFCSM1", f"ATCRA{rx}"):
            await self._at(cmd)
        self._header = tx

    async def _lines(self, tx: str, rx: str, request: str, key: str) -> list[str]:
        await self._set_target(tx, rx)
        lines = await self.command(request, timeout=6.0)
        joined = " ".join(lines).upper()
        if "NO DATA" in joined:
            raise ElmNoData(f"{key}: NO DATA")
        for err in ERRORS:
            if err in joined:
                raise ElmError(f"{key}: {err}")
        return lines

    async def request(self, req: LeafRequest) -> dict[str, Any]:
        """Send one Leaf diagnostic request and decode the reply."""
        return decode_reply(req, await self._lines(req.tx, req.rx, req.request, req.key))

    async def raw(self, tx: str, rx: str, request: str) -> bytes:
        """Send a read-only request and return the reassembled reply payload (incl. SID)."""
        return payload_from_lines(await self._lines(tx, rx, request, f"{tx}:{request}"), rx)
