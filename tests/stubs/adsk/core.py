"""Fake adsk.core: a single 'main thread' that runs fired custom events in order,
like Fusion does. Set `Application.get().paused = True` to simulate a main thread
blocked by a modal dialog (fired events are dropped and never run)."""

import queue
import threading


class CustomEventHandler:
    pass


class _Args:
    def __init__(self, info):
        self.additionalInfo = info


class _Event:
    def __init__(self):
        self.handlers = []

    def add(self, h):
        self.handlers.append(h)
        return True

    def remove(self, h):
        self.handlers.remove(h)
        return True


class _UI:
    def __init__(self):
        self.messages = []

    def messageBox(self, msg):
        self.messages.append(msg)


class _App:
    version = "0.0.0-stub"
    activeDocument = None
    activeProduct = None

    def __init__(self):
        self.userInterface = _UI()
        self.events = {}
        self.paused = False
        self._queue = queue.Queue()
        threading.Thread(target=self._main_loop, name="FakeFusionMain", daemon=True).start()

    def _main_loop(self):
        while True:
            event_id, info = self._queue.get()
            event = self.events.get(event_id)
            if event:
                for h in list(event.handlers):
                    h.notify(_Args(info))

    def registerCustomEvent(self, event_id):
        if event_id in self.events:
            raise RuntimeError("event already registered")
        self.events[event_id] = _Event()
        return self.events[event_id]

    def unregisterCustomEvent(self, event_id):
        if event_id not in self.events:
            raise RuntimeError("event not registered")
        del self.events[event_id]
        return True

    def fireCustomEvent(self, event_id, info):
        if not self.paused:
            self._queue.put((event_id, info))
        return True


_instance = None


class Application:
    @staticmethod
    def get():
        global _instance
        if _instance is None:
            _instance = _App()
        return _instance


class ObjectCollection:
    pass


class ValueInput:
    pass


class Point3D:
    pass


class DocumentTypes:
    FusionDesignDocumentType = 0


class ViewOrientations:
    pass
