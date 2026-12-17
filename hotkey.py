"""Raccourci clavier global (Ctrl+Alt+V) : lance/arrete la dictee meme sans le focus.

Windows seulement (user32.RegisterHotKey). Le hotkey DOIT etre enregistre dans le thread qui
fait ensuite la boucle de messages, d'ou le thread dedie. Chaque appui incremente un compteur
et reveille les clients en long-poll (GET /hotkey/wait). Si l'enregistrement echoue (combinaison
deja prise, systeme non Windows), le serveur continue sans le raccourci.
"""

import asyncio
import logging
import sys
import threading

logger = logging.getLogger("omega.hotkey")

WM_HOTKEY = 0x0312
WM_QUIT = 0x0012
MOD_ALT = 0x0001
MOD_CONTROL = 0x0002
MOD_NOREPEAT = 0x4000
VK_V = 0x56
HOTKEY_ID = 0x0A11
HOTKEY_LABEL = "Ctrl+Alt+V"


class HotkeyListener:
    def __init__(self) -> None:
        self._loop: asyncio.AbstractEventLoop | None = None
        self._thread: threading.Thread | None = None
        self._thread_id: int | None = None
        self._registered = threading.Event()
        self.seq = 0  # nombre d'appuis depuis le demarrage (ecrit dans la boucle asyncio)
        self._waiters: set[asyncio.Future[None]] = set()

    def start(self, loop: asyncio.AbstractEventLoop) -> None:
        if sys.platform != "win32":
            logger.warning("Raccourci global %s indisponible hors Windows", HOTKEY_LABEL)
            return
        self._loop = loop
        self._thread = threading.Thread(target=self._run, name="omega-hotkey", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        if self._thread_id is None:
            return
        import ctypes

        ctypes.windll.user32.PostThreadMessageW(self._thread_id, WM_QUIT, 0, 0)

    def _run(self) -> None:
        import ctypes
        from ctypes import wintypes

        user32 = ctypes.windll.user32
        kernel32 = ctypes.windll.kernel32
        user32.RegisterHotKey.argtypes = [wintypes.HWND, ctypes.c_int, wintypes.UINT, wintypes.UINT]
        user32.GetMessageW.argtypes = [ctypes.POINTER(wintypes.MSG), wintypes.HWND, wintypes.UINT, wintypes.UINT]
        user32.PostThreadMessageW.argtypes = [wintypes.DWORD, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM]
        if not user32.RegisterHotKey(None, HOTKEY_ID, MOD_CONTROL | MOD_ALT | MOD_NOREPEAT, VK_V):
            logger.warning(
                "Impossible d'enregistrer %s (deja utilise par une autre appli ?) : "
                "le raccourci global est desactive, le reste d'Omega fonctionne.",
                HOTKEY_LABEL,
            )
            return
        self._thread_id = kernel32.GetCurrentThreadId()
        logger.info("Raccourci global %s actif", HOTKEY_LABEL)
        try:
            msg = wintypes.MSG()
            while user32.GetMessageW(ctypes.byref(msg), None, 0, 0) > 0:
                if msg.message == WM_HOTKEY and msg.wParam == HOTKEY_ID and self._loop:
                    try:
                        self._loop.call_soon_threadsafe(self._fire)
                    except RuntimeError:  # boucle deja fermee
                        break
        finally:
            user32.UnregisterHotKey(None, HOTKEY_ID)
            self._thread_id = None

    def _fire(self) -> None:
        """Dans la boucle asyncio : compte l'appui et reveille les long-polls."""
        self.seq += 1
        for fut in self._waiters:
            if not fut.done():
                fut.set_result(None)

    async def wait(self, since: int, timeout: float) -> int:
        """Renvoie le compteur des que seq > since, ou au bout de `timeout` secondes."""
        if self.seq > since:
            return self.seq
        fut: asyncio.Future[None] = asyncio.get_running_loop().create_future()
        self._waiters.add(fut)
        try:
            await asyncio.wait_for(fut, timeout)
        except asyncio.TimeoutError:
            pass
        finally:
            self._waiters.discard(fut)
        return self.seq


HOTKEY = HotkeyListener()
