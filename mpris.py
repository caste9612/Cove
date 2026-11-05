"""Controlli multimediali di Linux (MPRIS su D-Bus) per Cove.

Con MPRIS i tasti Play/Pausa di tastiere e cuffie, playerctl e i widget media
di GNOME, KDE e delle barre (Waybar, Noctalia…) vedono Cove e ne comandano il
mix. È l'equivalente dei controlli SMTC che app.py usa su Windows, con gli
stessi segnali e slot.

dbus-fast gira con asyncio in un thread suo; i comandi arrivano da lì e i
segnali Qt li portano nel thread principale. Il modulo è separato da app.py
perché dbus-fast legge le firme D-Bus dalle annotazioni ('s', 'x'…).
"""
import asyncio
import sys
import threading

from PySide6.QtCore import QObject, Signal, Slot
from PySide6.QtMultimedia import QMediaPlayer

from dbus_fast import BusType, PropertyAccess, Variant
from dbus_fast.aio import MessageBus
from dbus_fast.service import ServiceInterface, dbus_property, method
from dbus_fast.service import signal as dbus_signal

BUS_NAME = "org.mpris.MediaPlayer2.cove"
OBJECT_PATH = "/org/mpris/MediaPlayer2"
TRACK_ID = "/dev/cove/Mix"
NO_TRACK = "/org/mpris/MediaPlayer2/TrackList/NoTrack"


class _Root(ServiceInterface):
    def __init__(self, owner: "MprisControls"):
        super().__init__("org.mpris.MediaPlayer2")
        self._owner = owner

    @method()
    def Raise(self):
        self._owner.raise_.emit()

    @method()
    def Quit(self):
        pass  # CanQuit è falso: Cove si chiude dal suo menu

    @dbus_property(access=PropertyAccess.READ)
    def CanQuit(self) -> "b":
        return False

    @dbus_property(access=PropertyAccess.READ)
    def CanRaise(self) -> "b":
        return True

    @dbus_property(access=PropertyAccess.READ)
    def HasTrackList(self) -> "b":
        return False

    @dbus_property(access=PropertyAccess.READ)
    def Identity(self) -> "s":
        return "Cove"

    @dbus_property(access=PropertyAccess.READ)
    def DesktopEntry(self) -> "s":
        return "cove"

    @dbus_property(access=PropertyAccess.READ)
    def SupportedUriSchemes(self) -> "as":
        return []

    @dbus_property(access=PropertyAccess.READ)
    def SupportedMimeTypes(self) -> "as":
        return []


class _Player(ServiceInterface):
    def __init__(self, owner: "MprisControls"):
        super().__init__("org.mpris.MediaPlayer2.Player")
        self._owner = owner
        self.status = "Stopped"
        self.title = ""

    def _metadata(self) -> dict:
        if not self.title:
            return {"mpris:trackid": Variant("o", NO_TRACK)}
        return {
            "mpris:trackid": Variant("o", TRACK_ID),
            "xesam:title": Variant("s", self.title),
            "xesam:artist": Variant("as", ["Cove"]),
        }

    def update(self, status: str, title: str) -> None:
        changed = {}
        if status != self.status:
            self.status = status
            changed["PlaybackStatus"] = status
        if title != self.title:
            self.title = title
            changed["Metadata"] = self._metadata()
            changed["CanPlay"] = changed["CanPause"] = bool(title)
        if changed:
            self.emit_properties_changed(changed)

    # ---- comandi ----

    @method()
    def Play(self):
        self._owner.play.emit()

    @method()
    def Pause(self):
        self._owner.pause.emit()

    @method()
    def PlayPause(self):
        self._owner.toggle.emit()

    @method()
    def Stop(self):
        self._owner.stop.emit()

    @method()
    def Next(self):
        pass  # un mix non ha brano successivo

    @method()
    def Previous(self):
        pass

    @method()
    def Seek(self, offset: "x"):
        pass

    @method()
    def SetPosition(self, track_id: "o", position: "x"):
        pass

    @method()
    def OpenUri(self, uri: "s"):
        pass

    @dbus_signal()
    def Seeked(self) -> "x":
        return 0

    # ---- proprietà ----

    @dbus_property(access=PropertyAccess.READ)
    def PlaybackStatus(self) -> "s":
        return self.status

    @dbus_property(access=PropertyAccess.READ)
    def Rate(self) -> "d":
        return 1.0

    @dbus_property(access=PropertyAccess.READ)
    def MinimumRate(self) -> "d":
        return 1.0

    @dbus_property(access=PropertyAccess.READ)
    def MaximumRate(self) -> "d":
        return 1.0

    @dbus_property(access=PropertyAccess.READ)
    def Metadata(self) -> "a{sv}":
        return self._metadata()

    @dbus_property(access=PropertyAccess.READ)
    def Volume(self) -> "d":
        return 1.0

    @dbus_property(access=PropertyAccess.READ)
    def Position(self) -> "x":
        return 0

    @dbus_property(access=PropertyAccess.READ)
    def CanGoNext(self) -> "b":
        return False

    @dbus_property(access=PropertyAccess.READ)
    def CanGoPrevious(self) -> "b":
        return False

    @dbus_property(access=PropertyAccess.READ)
    def CanPlay(self) -> "b":
        return bool(self.title)

    @dbus_property(access=PropertyAccess.READ)
    def CanPause(self) -> "b":
        return bool(self.title)

    @dbus_property(access=PropertyAccess.READ)
    def CanSeek(self) -> "b":
        return False

    @dbus_property(access=PropertyAccess.READ)
    def CanControl(self) -> "b":
        return True


class MprisControls(QObject):
    """Cove su MPRIS. Segnali e slot come WindowsMediaControls in app.py."""

    play = Signal()
    pause = Signal()
    stop = Signal()
    toggle = Signal()
    raise_ = Signal()

    def __init__(self, parent: QObject | None = None):
        super().__init__(parent)
        self._root = _Root(self)
        self._player = _Player(self)
        self._bus: MessageBus | None = None
        self._loop = asyncio.new_event_loop()
        self._ready = threading.Event()
        self._error: BaseException | None = None
        threading.Thread(target=self._run, name="mpris", daemon=True).start()
        self._ready.wait(5)
        if self._error:
            raise self._error

    def _run(self) -> None:
        asyncio.set_event_loop(self._loop)
        try:
            self._loop.run_until_complete(self._connect())
        except BaseException as e:  # niente bus di sessione, nome occupato…
            self._error = e
            self._ready.set()
            return
        self._ready.set()
        self._loop.run_forever()

    async def _connect(self) -> None:
        self._bus = await MessageBus(bus_type=BusType.SESSION).connect()
        self._bus.export(OBJECT_PATH, self._root)
        self._bus.export(OBJECT_PATH, self._player)
        await self._bus.request_name(BUS_NAME)

    def _call(self, fn, *args) -> None:
        if self._loop.is_running():
            self._loop.call_soon_threadsafe(fn, *args)

    @Slot(str)
    def set_track(self, title: str) -> None:
        self._call(self._update, None, title)

    @Slot(QMediaPlayer.PlaybackState)
    def set_state(self, state: QMediaPlayer.PlaybackState) -> None:
        status = {QMediaPlayer.PlayingState: "Playing",
                  QMediaPlayer.PausedState: "Paused"}.get(state, "Stopped")
        self._call(self._update, status, None)

    def _update(self, status: str | None, title: str | None) -> None:
        try:
            self._player.update(self._player.status if status is None else status,
                                self._player.title if title is None else title)
        except Exception as e:
            print(f"[mpris] {type(e).__name__}: {e}", file=sys.stderr)

    def close(self) -> None:
        def stop() -> None:
            if self._bus:
                self._bus.disconnect()
            self._loop.stop()
        self._call(stop)
