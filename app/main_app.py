"""Application shell with sidebar navigation."""

from __future__ import annotations

import flet as ft

from app import auth
from app import database
from app.components import muted, nav_button, app_footer
from app.pages import history, home, new_scan, settings
from app.paths import init_app_storage, logo_src
from app.theme import BG_MAIN, BG_SIDEBAR, FONT_FAMILY, PRIMARY, SIDEBAR_WIDTH, TEXT
from app.update_check import (
    GITHUB_REPO_URL,
    UpdateInfo,
    check_for_update_async,
    dismiss_update,
)


class ScannerApp:
    def __init__(self, page: ft.Page):
        self.page = page
        self.current_view = "home"
        self.history_session_id: int | None = None
        self.history_key: str | None = None
        self.resume_session_id: int | None = None
        self.admin_username: str | None = None
        self.admin_role: str | None = None
        self.pending_admin_action = None
        self.history_filters: dict[str, str] = {
            "sales_order": "",
            "date_from": "",
            "date_to": "",
            "status": "all",
        }

        page.title = "Picking Barcode Scanner"
        page.theme_mode = ft.ThemeMode.LIGHT
        page.theme = ft.Theme(font_family=FONT_FAMILY)
        page.padding = 0
        page.spacing = 0
        page.bgcolor = BG_MAIN

        database.init_db()
        auth.ensure_admins_file()
        restored = auth.load_persisted_session()
        if restored:
            self.admin_username = restored.username
            self.admin_role = restored.role
            page._session_username = restored.username
            page._session_role = restored.role
        else:
            stored_user = getattr(page, "_session_username", None)
            stored_role = getattr(page, "_session_role", None)
            if stored_user and not self.admin_username:
                self.admin_username = stored_user
                self.admin_role = stored_role
        auth.sync_with_cloud_background(force=True)
        try:
            from app import barcode_catalog

            barcode_catalog.sync_from_cloud_background()
        except Exception:
            pass

        page._scanner_app = self

        self.file_picker = ft.FilePicker()
        self.url_launcher = ft.UrlLauncher()
        page.services.append(self.file_picker)
        page.services.append(self.url_launcher)

        self.page_body = ft.Container(expand=True)
        self.update_banner = ft.Container(visible=False)
        # Tablets only: lift footer above the system taskbar. Desktop stays unchanged.
        footer_inset = 56.0 if page.platform.is_mobile() else 0.0
        self.content_area = ft.Container(
            content=ft.Column(
                [
                    self.update_banner,
                    self.page_body,
                    app_footer(bottom_inset=footer_inset),
                ],
                expand=True,
                spacing=0,
            ),
            expand=True,
        )
        self.nav_buttons: dict[str, ft.Container] = {}

        self.layout = ft.Row(
            [
                self._build_sidebar(),
                ft.VerticalDivider(width=1, color="#D0D0D0"),
                self.content_area,
            ],
            expand=True,
            spacing=0,
        )
        page.add(self.layout)
        try:
            self.navigate("home")
        except Exception as exc:
            self.page_body.content = ft.Container(
                content=ft.Column(
                    [
                        ft.Text(
                            "Home failed to load",
                            size=20,
                            weight=ft.FontWeight.BOLD,
                            color="#C62828",
                            font_family=FONT_FAMILY,
                        ),
                        ft.Text(str(exc), color=TEXT, font_family=FONT_FAMILY),
                        ft.OutlinedButton(
                            "Open New Scan",
                            icon=ft.Icons.QR_CODE_SCANNER,
                            on_click=lambda _: self.navigate("new_scan"),
                        ),
                    ],
                    spacing=12,
                ),
                padding=24,
            )
            self.page.update()
        try:
            self._start_update_check()
            self._start_auto_sync_scheduler()
            self._start_presence_scheduler()
        except Exception:
            pass

    def _start_auto_sync_scheduler(self) -> None:
        from app import scheduled_sync

        def on_status(message: str) -> None:
            lower = (message or "").lower()
            if not (
                "complete" in lower
                or "failed" in lower
                or "nothing to sync" in lower
                or "nothing to" in lower
            ):
                return

            def show():
                try:
                    self.show_snack(message, error="failed" in lower)
                except Exception:
                    pass

            try:
                self.page.run_thread(show)
            except Exception:
                show()

        scheduled_sync.start_auto_sync_scheduler(
            get_checker_username=lambda: self.admin_username,
            on_status=on_status,
        )

    def _start_presence_scheduler(self) -> None:
        from app import firebase_presence

        firebase_presence.start_presence_scheduler(
            get_user=lambda: (self.admin_username, self.admin_role),
        )

    def _publish_presence_now(self, *, online: bool = True) -> None:
        from app import firebase_presence

        if not firebase_presence.is_configured():
            return

        def work():
            try:
                firebase_presence.publish_heartbeat(
                    username=self.admin_username,
                    role=self.admin_role,
                    online=online,
                )
            except Exception:
                pass

        try:
            self.page.run_thread(work)
        except Exception:
            work()

    def _build_sidebar(self) -> ft.Container:
        self.nav_buttons = {
            "home": nav_button("Home", ft.Icons.HOME, True, lambda _: self.navigate("home")),
            "new_scan": nav_button("New Scan", ft.Icons.QR_CODE_SCANNER, False, lambda _: self.navigate("new_scan")),
            "history": nav_button("History", ft.Icons.LIST_ALT, False, lambda _: self.open_history()),
            "settings": nav_button("Settings", ft.Icons.SETTINGS, False, lambda _: self.navigate("settings")),
        }
        logo = ft.Container(
            content=ft.Image(
                src=logo_src(),
                width=SIDEBAR_WIDTH - 32,
                fit=ft.BoxFit.CONTAIN,
            ),
            bgcolor=ft.Colors.BLACK,
            border_radius=8,
            padding=ft.Padding.symmetric(horizontal=8, vertical=10),
            margin=ft.Margin.only(top=80),
            alignment=ft.Alignment(0, 0),
        )
        self._user_status_dot = ft.Container(
            width=10,
            height=10,
            border_radius=5,
            bgcolor="#2E7D32",
            opacity=1,
            animate_opacity=ft.Animation(500, ft.AnimationCurve.EASE_IN_OUT),
        )
        self._user_status_name = ft.Text(
            "",
            size=13,
            weight=ft.FontWeight.W_600,
            color=TEXT,
            font_family=FONT_FAMILY,
            text_align=ft.TextAlign.CENTER,
            max_lines=2,
            overflow=ft.TextOverflow.ELLIPSIS,
        )
        self._user_status_panel = ft.Container(
            visible=False,
            width=SIDEBAR_WIDTH - 32,
            bgcolor=ft.Colors.WHITE,
            border_radius=8,
            padding=ft.Padding.symmetric(horizontal=10, vertical=10),
            content=ft.Column(
                [
                    muted("Signed in"),
                    ft.Row(
                        [
                            self._user_status_dot,
                            self._user_status_name,
                        ],
                        spacing=8,
                        alignment=ft.MainAxisAlignment.CENTER,
                        vertical_alignment=ft.CrossAxisAlignment.CENTER,
                    ),
                ],
                spacing=6,
                horizontal_alignment=ft.CrossAxisAlignment.CENTER,
                tight=True,
            ),
        )
        sidebar_column = ft.Column(
            [
                logo,
                self._user_status_panel,
                self.nav_buttons["home"],
                self.nav_buttons["new_scan"],
                self.nav_buttons["history"],
                self.nav_buttons["settings"],
            ],
            horizontal_alignment=ft.CrossAxisAlignment.CENTER,
            spacing=16,
        )
        sidebar_body = (
            ft.SafeArea(
                content=sidebar_column,
                minimum_padding=ft.Padding.only(top=12),
            )
            if self.page.platform.is_mobile()
            else sidebar_column
        )
        self._refresh_sidebar_user()
        self._start_user_status_blink()
        return ft.Container(
            content=sidebar_body,
            width=SIDEBAR_WIDTH,
            bgcolor=BG_SIDEBAR,
            padding=ft.Padding.only(left=16, right=16, bottom=12),
        )

    def _refresh_sidebar_user(self) -> None:
        panel = getattr(self, "_user_status_panel", None)
        name_label = getattr(self, "_user_status_name", None)
        if panel is None or name_label is None:
            return
        if self.admin_username:
            name_label.value = self.admin_username
            panel.visible = True
        else:
            name_label.value = ""
            panel.visible = False
            dot = getattr(self, "_user_status_dot", None)
            if dot is not None:
                dot.opacity = 1
        try:
            self.page.update()
        except Exception:
            pass

    def _start_user_status_blink(self) -> None:
        if getattr(self, "_user_status_blink_started", False):
            return
        self._user_status_blink_started = True

        def loop():
            import time

            while True:
                try:
                    dot = getattr(self, "_user_status_dot", None)
                    if dot is not None and self.admin_username:
                        current = float(dot.opacity if dot.opacity is not None else 1)
                        dot.opacity = 0.25 if current > 0.6 else 1.0
                        try:
                            dot.update()
                        except Exception:
                            try:
                                self.page.update()
                            except Exception:
                                pass
                except Exception:
                    pass
                time.sleep(0.7)

        try:
            self.page.run_thread(loop)
        except Exception:
            import threading

            threading.Thread(target=loop, name="user-status-blink", daemon=True).start()


    def show_snack(self, message: str, *, error: bool = False):
        self.page.show_dialog(
            ft.SnackBar(
                content=ft.Text(message, color=ft.Colors.WHITE),
                bgcolor="#E53935" if error else "#323232",
            )
        )

    def _start_update_check(self) -> None:
        def on_result(info: UpdateInfo | None):
            if not info:
                return

            def show_banner():
                try:
                    self._show_update_banner(info)
                except Exception:
                    pass

            try:
                self.page.run_thread(show_banner)
            except Exception:
                show_banner()

        check_for_update_async(on_result)

    def _show_update_banner(self, info: UpdateInfo) -> None:
        release_url = (info.release_url or GITHUB_REPO_URL).strip()
        # Prefer the releases landing page so tablets can download the APK.
        open_url = (
            f"{GITHUB_REPO_URL}/releases/tag/v{info.latest_version}"
            if info.latest_version
            else release_url
        )

        def on_dismiss(_=None):
            dismiss_update(info.latest_version)
            self.update_banner.visible = False
            self.update_banner.content = None
            self.page.update()

        async def on_open(_=None):
            await self._open_release_url(open_url)

        self.update_banner.content = ft.Container(
            bgcolor="#FFF8E1",
            border=ft.Border(bottom=ft.BorderSide(1, "#FFD54F")),
            padding=ft.Padding.symmetric(horizontal=16, vertical=10),
            content=ft.Row(
                [
                    ft.Icon(ft.Icons.SYSTEM_UPDATE, color="#F9A825", size=22),
                    ft.Text(
                        f"New update available: v{info.latest_version} "
                        f"(you have v{info.current_version})",
                        size=13,
                        color=TEXT,
                        font_family=FONT_FAMILY,
                        expand=True,
                    ),
                    ft.FilledButton(
                        "View update",
                        style=ft.ButtonStyle(bgcolor=PRIMARY, color=ft.Colors.WHITE),
                        on_click=on_open,
                    ),
                    ft.IconButton(
                        icon=ft.Icons.CLOSE,
                        icon_size=18,
                        tooltip="Dismiss",
                        on_click=on_dismiss,
                    ),
                ],
                spacing=8,
                vertical_alignment=ft.CrossAxisAlignment.CENTER,
            ),
        )
        self.update_banner.visible = True
        self.page.update()

    async def _open_release_url(self, url: str) -> None:
        """Open the GitHub release page (in-app browser first, then system browser)."""
        target = (url or GITHUB_REPO_URL).strip()
        opened = await self._try_launch_url(target)
        if opened:
            return
        # Always give the user a tappable/copyable link if launch fails.
        self._show_update_link_dialog(target)

    async def _try_launch_url(self, target: str) -> bool:
        # In-app web view works on Android without package-visibility <queries>.
        # External browser needs those queries (patched into the APK at build time).
        modes = [
            ft.LaunchMode.IN_APP_WEB_VIEW,
            ft.LaunchMode.IN_APP_BROWSER_VIEW,
            ft.LaunchMode.EXTERNAL_APPLICATION,
            ft.LaunchMode.PLATFORM_DEFAULT,
        ]
        launcher = self.url_launcher
        for mode in modes:
            try:
                # Capture the Flutter plugin return value (False = failed to open).
                result = await launcher._invoke_method(
                    "launch_url",
                    {
                        "url": target,
                        "mode": mode,
                        "web_view_configuration": None,
                        "browser_configuration": None,
                        "web_only_window_name": None,
                    },
                )
                if result is False:
                    continue
                return True
            except Exception:
                continue

        # Desktop fallback
        try:
            import webbrowser

            if webbrowser.open(target):
                return True
        except Exception:
            pass

        try:
            import os
            import subprocess
            import sys

            if sys.platform.startswith("win"):
                os.startfile(target)  # type: ignore[attr-defined]
                return True
            if sys.platform == "darwin":
                subprocess.Popen(["open", target])
                return True
            subprocess.Popen(["xdg-open", target])
            return True
        except Exception:
            return False

    def _show_update_link_dialog(self, url: str) -> None:
        async def retry_open(_=None):
            opened = await self._try_launch_url(url)
            if opened:
                self.page.pop_dialog()
            else:
                self.show_snack(
                    "Could not open browser. Long-press the link to copy it.",
                    error=True,
                )

        link = ft.Text(
            spans=[
                ft.TextSpan(
                    url,
                    style=ft.TextStyle(
                        color=PRIMARY,
                        decoration=ft.TextDecoration.UNDERLINE,
                        size=13,
                    ),
                    url=url,
                    on_click=retry_open,
                )
            ],
            selectable=True,
            font_family=FONT_FAMILY,
        )

        self.page.show_dialog(
            ft.AlertDialog(
                modal=True,
                title=ft.Text("Download update", font_family=FONT_FAMILY),
                content=ft.Column(
                    [
                        ft.Text(
                            "Open this page in your browser to download the latest APK:",
                            font_family=FONT_FAMILY,
                            size=13,
                        ),
                        link,
                    ],
                    tight=True,
                    spacing=12,
                    width=420,
                ),
                actions=[
                    ft.TextButton("Close", on_click=lambda _: self.page.pop_dialog()),
                    ft.TextButton("Open page", on_click=retry_open),
                ],
            )
        )

    def open_history(self) -> None:
        """History from the sidebar. Admins start on every session, not the last filter."""
        if auth.can_search_all_sessions(self.admin_role):
            self.history_filters = {
                "sales_order": "",
                "date_from": "",
                "date_to": "",
                "status": "all",
            }
        self.navigate("history")

    def navigate(
        self,
        view: str,
        *,
        session_id: int | None = None,
        history_key: str | None = None,
        resume: bool = False,
    ):
        self.current_view = view
        if resume and session_id is not None:
            self.resume_session_id = session_id
            self.history_session_id = None
            self.history_key = None
        elif view == "history_detail" and history_key:
            self.history_key = history_key
            self.history_session_id = None
            self.resume_session_id = None
        elif view == "history_detail" and session_id is not None:
            self.history_session_id = session_id
            self.history_key = None
            self.resume_session_id = None
        elif view == "history":
            self.history_session_id = session_id
            self.history_key = None
            self.resume_session_id = None
        elif view not in ("history", "history_detail"):
            self.history_session_id = None
            self.history_key = None
            if not resume:
                self.resume_session_id = None

        for key, btn in self.nav_buttons.items():
            active = key == view or (view == "history_detail" and key == "history")
            inner = btn.content
            inner.bgcolor = "#1E88E5" if active else "#42A5F5"

        if view != "home":
            self.page._home_dashboard_token = None

        if view == "home":
            self.page_body.content = home.build(
                self.page,
                self.navigate,
                self.show_snack,
                self.file_picker,
                admin_username=self.admin_username,
                admin_role=self.admin_role,
            )
        elif view == "settings":
            self.page_body.content = settings.build(
                self.page,
                self.navigate,
                self.show_snack,
                self.file_picker,
                admin_username=self.admin_username,
                admin_role=self.admin_role,
                login_admin=self.login_admin,
                logout_admin=self.logout_admin,
                create_user=self.create_user,
                set_user_password=self.set_user_password,
                set_user_role=self.set_user_role,
                delete_admin_user=self.delete_admin_user,
                list_admin_users=self.list_admin_users,
            )
        elif view == "new_scan":
            scan_focus: dict = {}
            self.page_body.content = new_scan.build(
                self.page,
                self.navigate,
                self.show_snack,
                self.file_picker,
                resume_session_id=self.resume_session_id,
                scan_focus=scan_focus,
                logged_in_username=self.admin_username,
                logged_in_role=self.admin_role,
                login_admin=self.login_admin,
                get_logged_in=self.get_logged_in,
            )
            self.resume_session_id = None
            self.page.update()
            post_build = scan_focus.get("post_build")
            if post_build:
                post_build()
            return
        elif view in ("history", "history_detail"):
            try:
                if view == "history_detail" and (
                    self.history_key or self.history_session_id is not None
                ):
                    self.page_body.content = history.build_session_detail(
                        self.page,
                        self.navigate,
                        self.show_snack,
                        self.file_picker,
                        session_id=self.history_session_id or 0,
                        history_key=self.history_key,
                        admin_username=self.admin_username,
                        admin_role=self.admin_role,
                        login_admin=self.login_admin,
                        logout_admin=self.logout_admin,
                        queue_admin_action=lambda fn: setattr(self, "pending_admin_action", fn),
                    )
                else:
                    self.page_body.content = history.build(
                        self.page,
                        self.navigate,
                        self.show_snack,
                        self.file_picker,
                        admin_username=self.admin_username,
                        admin_role=self.admin_role,
                        login_admin=self.login_admin,
                        logout_admin=self.logout_admin,
                        queue_admin_action=lambda fn: setattr(self, "pending_admin_action", fn),
                        filters=self.history_filters,
                        on_filters_change=lambda f: setattr(self, "history_filters", f),
                    )
            except Exception as exc:
                import traceback

                traceback.print_exc()
                self.page_body.content = ft.Container(
                    content=ft.Column(
                        [
                            ft.Text("History failed to load", size=20, weight=ft.FontWeight.BOLD),
                            ft.Text(str(exc), color="#E53935"),
                        ],
                        spacing=12,
                    ),
                    padding=24,
                )
                self.show_snack(f"History error: {exc}", error=True)
            if self.pending_admin_action:
                action = self.pending_admin_action
                self.pending_admin_action = None
                action()

        self.page.update()

    @property
    def is_admin(self) -> bool:
        return self.admin_username is not None

    def login_admin(self, username: str, password: str) -> bool:
        account = auth.authenticate(username, password)
        if account:
            self.admin_username = account.username
            self.admin_role = account.role
            self.page._session_username = account.username
            self.page._session_role = account.role
            auth.save_persisted_session(account.username, account.role)
            self._refresh_sidebar_user()
            self._publish_presence_now(online=True)
            return True
        return False

    def get_logged_in(self) -> tuple[str | None, str | None]:
        if self.admin_username:
            # Refresh role from disk in case cloud sync migrated checker → picker.
            account = auth.get_account(self.admin_username)
            if account and account.role != self.admin_role:
                self.admin_role = account.role
                self.page._session_role = account.role
                auth.save_persisted_session(account.username, account.role)
            return self.admin_username, self.admin_role
        stored_user = getattr(self.page, "_session_username", None)
        stored_role = getattr(self.page, "_session_role", None)
        if stored_user:
            self.admin_username = stored_user
            self.admin_role = stored_role
            self._refresh_sidebar_user()
            return stored_user, stored_role
        restored = auth.load_persisted_session()
        if restored:
            self.admin_username = restored.username
            self.admin_role = restored.role
            self.page._session_username = restored.username
            self.page._session_role = restored.role
            self._refresh_sidebar_user()
            return restored.username, restored.role
        return None, None

    def logout_admin(self) -> None:
        self.admin_username = None
        self.admin_role = None
        self.page._session_username = None
        self.page._session_role = None
        auth.clear_persisted_session()
        self._refresh_sidebar_user()
        # Device stays open; clear logged-in user on the presence board.
        self._publish_presence_now(online=True)

    def create_user(
        self,
        username: str,
        password: str,
        *,
        role: str = auth.ROLE_ADMIN,
    ) -> auth.AdminAccount:
        if not self.admin_username:
            raise PermissionError("Admin login required.")
        return auth.create_user(self.admin_username, username, password, role=role)

    def delete_admin_user(self, username: str) -> None:
        if not self.admin_username:
            raise PermissionError("Admin login required.")
        auth.delete_admin(self.admin_username, username)

    def set_user_password(self, username: str, new_password: str) -> None:
        if not self.admin_username:
            raise PermissionError("Admin login required.")
        auth.set_user_password(self.admin_username, username, new_password)

    def set_user_role(self, username: str, role: str) -> auth.AdminAccount:
        if not self.admin_username:
            raise PermissionError("Admin login required.")
        return auth.set_user_role(self.admin_username, username, role)

    def list_admin_users(self) -> list[auth.AdminAccount]:
        if not self.admin_username:
            raise PermissionError("Admin login required.")
        return auth.list_admin_accounts(self.admin_username)


def main(page: ft.Page):
    # Show something immediately so Android never sits on a blank frame.
    page.bgcolor = BG_MAIN
    page.padding = 24
    status = ft.Text(
        "Starting Picking Barcode Scanner…",
        size=18,
        color=TEXT,
        font_family=FONT_FAMILY,
    )
    page.add(status)
    page.update()

    async def bootstrap():
        try:
            status.value = "Preparing storage…"
            page.update()
            await init_app_storage(page)

            if not page.web and not page.platform.is_mobile():
                page.window.width = 1280
                page.window.height = 800
                page.window.min_width = 900
                page.window.min_height = 600
                page.window.max_width = None
                page.window.max_height = None
                page.window.resizable = True
                page.window.maximizable = True
                page.window.minimizable = True
                page.window.full_screen = False
                await page.window.center()
                await page.window.to_front()

            status.value = "Loading app…"
            page.update()
            # Keep the status text until ScannerApp has added the real UI.
            # Clearing first can leave Android on a blank frame if init fails mid-way.
            page.padding = 0
            ScannerApp(page)
            try:
                if status in page.controls:
                    page.controls.remove(status)
            except Exception:
                # Fall back: drop any leftover bootstrap controls except the app shell.
                if len(page.controls) > 1:
                    page.controls[:] = page.controls[-1:]
            page.update()
        except Exception as exc:
            import traceback

            details = "".join(
                traceback.format_exception(type(exc), exc, exc.__traceback__)
            )
            try:
                from app.paths import get_data_dir

                err_path = get_data_dir() / "startup_err.txt"
                err_path.write_text(details, encoding="utf-8")
            except Exception:
                pass
            page.controls.clear()
            page.add(
                ft.Container(
                    content=ft.Column(
                        [
                            ft.Text(
                                "App failed to start",
                                size=22,
                                weight=ft.FontWeight.BOLD,
                                color="#C62828",
                                font_family=FONT_FAMILY,
                            ),
                            ft.Text(str(exc), size=14, color=TEXT, font_family=FONT_FAMILY),
                            ft.Text(
                                "Reinstall v1.8.29+ or send startup_err.txt from app data.",
                                size=12,
                                color="#616161",
                                font_family=FONT_FAMILY,
                            ),
                        ],
                        spacing=12,
                        scroll=ft.ScrollMode.AUTO,
                    ),
                    padding=24,
                    expand=True,
                )
            )
            page.update()

    page.run_task(bootstrap)
