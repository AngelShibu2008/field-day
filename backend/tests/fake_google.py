"""FAKE Google OAuth + Calendar server for tests (httpx.MockTransport). Not real Google behaviour
beyond the request/response shapes documented in the Calendar API reference."""

import json
from urllib.parse import parse_qs

import httpx

from backend.services import google_calendar as gc


class FakeGoogle:
    def __init__(self):
        self.granted = [gc.SCOPE_FREEBUSY]
        self.busy: list[dict[str, str]] = []
        self.events: dict[str, dict] = {}
        self.requests: list[httpx.Request] = []
        self.token_counter = 0
        self.refresh_fails = False
        self.revoked: list[str] = []
        self.last_verifier: str | None = None
        self.calendar_events: dict[str, list[dict]] = {"primary": []}  # for events.list (import)
        self.failing_calendars: set[str] = set()
        self.calendar_list = [{"id": "me@example.com", "summary": "Me", "primary": True, "timeZone": "America/Los_Angeles"},
                              {"id": "team@example.com", "summary": "Team", "timeZone": "America/New_York"}]
        self.page_size = 2  # force pagination in tests

    def _token(self, refresh: bool) -> dict:
        self.token_counter += 1
        body = {"access_token": f"access-{self.token_counter}-SECRET", "expires_in": 3600,
                "scope": " ".join(self.granted), "token_type": "Bearer"}
        if not refresh:
            body["refresh_token"] = "refresh-SECRET"
        return body

    def handler(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        url = str(request.url)
        if url.startswith(gc.TOKEN_URL):
            form = {k: v[0] for k, v in parse_qs(request.content.decode()).items()}
            if form["grant_type"] == "authorization_code":
                self.last_verifier = form.get("code_verifier")
                if form["code"] not in ("good-code", "good-code-write", "good-code-import"):
                    return httpx.Response(400, json={"error": "invalid_grant"})
                if form["code"] == "good-code-import":
                    self.granted = sorted(set(self.granted) | {gc.SCOPE_EVENTS_READ, gc.SCOPE_CALENDAR_LIST})
                if form["code"] == "good-code-write":  # e2e: consent page approved the write scope too
                    self.granted = sorted(set(self.granted) | {gc.SCOPE_EVENTS})
                return httpx.Response(200, json=self._token(False))
            if self.refresh_fails:
                return httpx.Response(400, json={"error": "invalid_grant"})
            return httpx.Response(200, json=self._token(True))
        if url.startswith(gc.REVOKE_URL):
            self.revoked.append(parse_qs(request.content.decode())["token"][0])
            return httpx.Response(200)
        assert request.headers.get("authorization", "").startswith("Bearer access-")
        path = request.url.path
        if path.endswith("/freeBusy"):
            body = json.loads(request.content)
            return httpx.Response(200, json={"kind": "calendar#freeBusy", "calendars": {
                item["id"]: {"busy": self.busy} for item in body["items"]}})
        if path.endswith("/users/me/calendarList"):
            if gc.SCOPE_CALENDAR_LIST not in self.granted:
                return httpx.Response(403, json={"error": {"message": "insufficient scopes"}})
            return httpx.Response(200, json={"items": self.calendar_list})
        if request.method == "GET" and path.endswith("/events"):
            if gc.SCOPE_EVENTS_READ not in self.granted:
                return httpx.Response(403, json={"error": {"message": "insufficient scopes"}})
            cal = path.split("/calendars/")[1].rsplit("/events", 1)[0]
            from urllib.parse import unquote

            cal = unquote(cal)
            if cal in self.failing_calendars:
                return httpx.Response(503, json={"error": {"message": "backend error"}})
            assert request.url.params["singleEvents"] == "true"
            items = self.calendar_events.get(cal, [])
            start = int(request.url.params.get("pageToken") or 0)
            page = items[start:start + self.page_size]
            body = {"timeZone": "America/Los_Angeles", "items": page}
            if start + self.page_size < len(items):
                body["nextPageToken"] = str(start + self.page_size)
            return httpx.Response(200, json=body)
        if "/events" in path:
            if gc.SCOPE_EVENTS not in self.granted:
                return httpx.Response(403, json={"error": {"message": "insufficient scopes"}})
            event_id = path.rsplit("/", 1)[-1]
            if request.method == "POST":
                body = json.loads(request.content)
                if body["id"] in self.events:
                    return httpx.Response(409, json={"error": {"message": "duplicate"}})
                self.events[body["id"]] = body
                return httpx.Response(200, json=body)
            if request.method in ("PUT", "PATCH"):
                if event_id not in self.events:
                    return httpx.Response(404, json={})
                self.events[event_id].update(json.loads(request.content))
                return httpx.Response(200, json=self.events[event_id])
            if request.method == "DELETE":
                return httpx.Response(204 if self.events.pop(event_id, None) else 410)
        return httpx.Response(404, json={"error": "unknown fake path"})

    def install(self):
        gc.set_transport(httpx.MockTransport(self.handler))
        return self
