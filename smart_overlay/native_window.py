"""То, что Qt не умеет сам: скрытие окон от захвата экрана, сквозные клики и поведение окон на macOS."""

import sys

if sys.platform == "darwin":
    import AppKit
    import objc
    from Foundation import NSActivityUserInitiatedAllowingIdleSystemSleep, NSProcessInfo

    # На всех рабочих столах и поверх программ, развёрнутых на весь экран; не участвует в переключении окон
    COLLECTION_BEHAVIOR = (
        AppKit.NSWindowCollectionBehaviorCanJoinAllSpaces
        | AppKit.NSWindowCollectionBehaviorStationary
        | AppKit.NSWindowCollectionBehaviorIgnoresCycle
        | AppKit.NSWindowCollectionBehaviorFullScreenAuxiliary
    )
    _activity = None

    def _ns_window(widget):
        return objc.objc_object(c_void_p=int(widget.winId())).window()

    def prepare_application() -> None:
        """В Dock значок Smart Overlay.app, а не Python; система не усыпляет программу, пока окна скрыты (App Nap)."""
        global _activity
        AppKit.NSApplication.sharedApplication().setActivationPolicy_(AppKit.NSApplicationActivationPolicyAccessory)
        _activity = NSProcessInfo.processInfo().beginActivityWithOptions_reason_(
            NSActivityUserInitiatedAllowingIdleSystemSleep, "Listening to system audio"
        )

    def prepare_window(widget) -> None:
        window = _ns_window(widget)
        window.setCollectionBehavior_(COLLECTION_BEHAVIOR)
        window.setLevel_(AppKit.NSStatusWindowLevel)
        # Щелчок по окну не должен забирать фокус у активной программы. Qt этого стиля не ставит, а macOS, если менять
        # его у готового окна, не сообщает об этом оконному серверу — поэтому отдельно закрытый метод.
        window.setStyleMask_(window.styleMask() | AppKit.NSWindowStyleMaskNonactivatingPanel)
        if window.respondsToSelector_(b"_setPreventsActivation:"):
            window._setPreventsActivation_(True)

    def set_capture_excluded(widget, excluded: bool) -> None:
        _ns_window(widget).setSharingType_(AppKit.NSWindowSharingNone if excluded else AppKit.NSWindowSharingReadOnly)

    def set_click_through(widget, enabled: bool) -> None:
        _ns_window(widget).setIgnoresMouseEvents_(enabled)

else:
    import ctypes

    WDA_NONE = 0x0
    WDA_EXCLUDEFROMCAPTURE = 0x11
    GWL_EXSTYLE = -20
    WS_EX_TRANSPARENT = 0x20
    WS_EX_LAYERED = 0x80000

    def prepare_application() -> None:
        pass

    def prepare_window(widget) -> None:
        pass

    def set_capture_excluded(widget, excluded: bool) -> None:
        affinity = WDA_EXCLUDEFROMCAPTURE if excluded else WDA_NONE
        ctypes.windll.user32.SetWindowDisplayAffinity(int(widget.winId()), affinity)

    def set_click_through(widget, enabled: bool) -> None:
        """Сквозные клики — стиль WS_EX_TRANSPARENT у «слоистого» окна (полупрозрачные окна Qt такие и есть)."""
        user32 = ctypes.windll.user32
        hwnd = int(widget.winId())
        style = user32.GetWindowLongW(hwnd, GWL_EXSTYLE)
        if not enabled:
            style &= ~WS_EX_TRANSPARENT
        elif style & WS_EX_LAYERED:
            style |= WS_EX_TRANSPARENT
        user32.SetWindowLongW(hwnd, GWL_EXSTYLE, style)
