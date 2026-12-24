"""Regression tests for organizer workspace routing."""

from __future__ import annotations

import os

import pytest
from httpx import ASGITransport, AsyncClient

from fastapi_app import app
from portal.auth import create_user_token
from portal.database import (
    configure,
    create_event,
    create_room,
    create_user,
    dispose,
    get_event_by_slug,
    get_session,
    init_db,
    list_memberships_for_event,
    set_event_membership,
    set_room_membership,
)
from portal.workspace_routing import legacy_admin_to_workspace_path, workspace_to_admin_path

os.environ["BOOTH_ACCESS_TOKEN"] = ""


@pytest.fixture(autouse=True)
async def setup_db():
    configure("sqlite+aiosqlite://")
    await init_db()
    yield
    await dispose()


def client():
    return AsyncClient(
        transport=ASGITransport(app=app),
        base_url="http://test",
        cookies={"admin_csrf": "test-csrf-token"},
        headers={"X-CSRF-Token": "test-csrf-token"},
    )


@pytest.mark.parametrize(
    ("workspace_path", "handler_path"),
    [
        ("/workspace/events", "/admin/events"),
        ("/workspace/setup", "/admin/setup"),
        ("/workspace/events/1/caption-overlays/", "/admin/events/1/caption-overlays/"),
        ("/workspace/api/events/1/api-keys", "/admin/api/events/1/api-keys"),
        (
            "/workspace/models/supertonic/trigger_download",
            "/admin/models/supertonic/trigger_download",
        ),
        (
            "/workspace/models/supertonic/download_progress",
            "/admin/models/supertonic/download_progress",
        ),
        (
            "/api/workspace/events/1/rooms/2/transcripts/en",
            "/api/admin/events/1/rooms/2/transcripts/en",
        ),
        ("/api/workspace/providers/translation/models", "/api/admin/providers/translation/models"),
        (
            "/workspace/events/1/rooms/2/booths/3/tokens/" + "a1b2c3d4" * 8 + "/revoke",
            "/admin/events/1/rooms/2/booths/3/tokens/" + "a1b2c3d4" * 8 + "/revoke",
        ),
        (
            "/workspace/events/1/rooms/2/ai-vocabulary/upload",
            "/admin/events/1/rooms/2/ai-vocabulary/upload",
        ),
        (
            "/workspace/events/1/rooms/2/ai-vocabulary/export",
            "/admin/events/1/rooms/2/ai-vocabulary/export",
        ),
        (
            "/workspace/events/1/rooms/2/ai-vocabulary/delete",
            "/admin/events/1/rooms/2/ai-vocabulary/delete",
        ),
        (
            "/workspace/events/1/rooms/2/ai-vocabulary/suggest",
            "/admin/events/1/rooms/2/ai-vocabulary/suggest",
        ),
        (
            "/workspace/events/1/rooms/2/ai-vocabulary/accept",
            "/admin/events/1/rooms/2/ai-vocabulary/accept",
        ),
        ("/workspace/events/1/attendance", "/admin/events/1/attendance"),
        ("/workspace/events/1/attendance/", "/admin/events/1/attendance/"),
        ("/workspace/events/1/attendance/export", "/admin/events/1/attendance/export"),
        ("/workspace/events/1/attendance/export/", "/admin/events/1/attendance/export/"),
    ],
)
@pytest.mark.anyio
async def test_workspace_route_inventory_maps_only_known_route_families(workspace_path, handler_path):
    assert workspace_to_admin_path(workspace_path) == handler_path
    assert legacy_admin_to_workspace_path(handler_path) == workspace_path


@pytest.mark.anyio
async def test_my_events_is_not_mapped_but_legacy_admin_home_still_points_to_it():
    # "/workspace/" is "My events" (#766), served by its own route.
    assert workspace_to_admin_path("/workspace/") is None
    assert workspace_to_admin_path("/workspace") is None
    assert legacy_admin_to_workspace_path("/admin/") == "/workspace/"


@pytest.mark.parametrize(
    "path",
    [
        "/workspace/eventspoof",
        "/workspace/events/1/not-a-route",
        "/workspace/setup/unknown",
        "/workspace/api/events/1/not-a-route",
        "/workspace/models",
        "/workspace/models/future-route",
        "/workspace/models/supertonic/future-route",
        "/api/workspace/events/1/not-a-route",
        "/api/workspace/providers/future-route",
        "/workspace/events/1/rooms/2/booths/3/tokens/not-hex!/revoke",
        "/workspace/events/1/rooms/2/booths/3/tokens/abc123/revoke",
        "/workspace/events/1/rooms/2/booths/3/tokens/" + "A1B2C3D4" * 8 + "/revoke",
        "/workspace/events/1/rooms/2/booths/3/tokens/" + "a1b2c3d4" * 8 + "0/revoke",
        "/workspace/events/1/rooms/2/ai-vocabulary/bogus",
        "/workspace/events/1/attendance/anything",
        "/workspace/events/1/attendance//",
        "/workspace/events/1/attendancepoof",
        "/workspace/events/1/attendance/export/extra",
    ],
)
@pytest.mark.anyio
async def test_workspace_route_inventory_rejects_unknown_and_deep_paths(path):
    assert workspace_to_admin_path(path) is None


@pytest.fixture
async def organizer():
    async with get_session() as session:
        event = await create_event(session, slug="shared-event", display_name="Shared Event")
        # Existing owners got hosting access in migration 029; creating events needs it.
        user = await create_user(session, email="owner@example.com", display_name="Event Owner", can_host=True)
        await set_event_membership(session, user_id=user.id, event_id=event.id, role="event_owner")
        event_id = event.id
        user_id = user.id
        email = user.email

    user_token = create_user_token(user_id=user_id, email=email)
    from portal.auth import decode_token, generate_admin_csrf_token

    csrf_token = generate_admin_csrf_token(decode_token(user_token)["jti"])

    return {
        "event_id": event_id,
        "user_id": user_id,
        "cookies": {
            "user_token": user_token,
            "admin_csrf": csrf_token,
        },
    }


@pytest.mark.anyio
async def test_event_owner_manages_event_from_workspace_namespace(organizer):
    async with client() as http:
        response = await http.get(
            f"/workspace/events/{organizer['event_id']}/",
            cookies=organizer["cookies"],
        )

    assert response.status_code == 200
    assert "Shared Event" in response.text
    assert f"/workspace/events/{organizer['event_id']}/rooms/" in response.text
    assert f"/admin/events/{organizer['event_id']}/rooms/" not in response.text


@pytest.mark.anyio
async def test_legacy_admin_event_url_redirects_owner_and_preserves_query(organizer):
    async with client() as http:
        response = await http.get(
            f"/admin/events/{organizer['event_id']}/rooms/?search=main%20hall",
            cookies=organizer["cookies"],
            follow_redirects=False,
        )

    assert response.status_code == 307
    assert response.headers["location"] == (f"/workspace/events/{organizer['event_id']}/rooms/?search=main%20hall")


@pytest.mark.anyio
async def test_workspace_form_submission_rejects_missing_csrf(organizer):
    async with AsyncClient(
        transport=ASGITransport(app=app),
        base_url="http://test",
    ) as http:
        response = await http.post(
            f"/workspace/events/{organizer['event_id']}/rooms/",
            data={"display_name": "Main Hall"},
            cookies=organizer["cookies"],
            follow_redirects=False,
        )

    assert response.status_code == 403


@pytest.mark.anyio
async def test_workspace_form_submission_stays_in_workspace_namespace(organizer):
    async with client() as http:
        response = await http.post(
            f"/workspace/events/{organizer['event_id']}/rooms/",
            data={
                "display_name": "Main Hall",
                "csrf_token": organizer["cookies"]["admin_csrf"],
            },
            headers={"X-CSRF-Token": organizer["cookies"]["admin_csrf"]},
            cookies=organizer["cookies"],
            follow_redirects=False,
        )
    print(response.text)
    assert response.status_code == 303
    assert response.headers["location"] == f"/workspace/events/{organizer['event_id']}/rooms/"


@pytest.mark.anyio
async def test_admin_retains_admin_namespace(organizer):
    async with get_session() as s:
        admin_user = await create_user(
            s,
            email="superadmin@test.com",
            display_name="Super Admin",
            password_hash="hash",
            is_admin=True,
        )
    cookies = {"user_token": create_user_token(user_id=admin_user.id, email=admin_user.email, is_admin=True)}
    async with client() as http:
        response = await http.get(
            f"/admin/events/{organizer['event_id']}/",
            cookies=cookies,
            follow_redirects=False,
        )

    assert response.status_code == 200
    assert f"/admin/events/{organizer['event_id']}/rooms/" in response.text
    assert f"/workspace/events/{organizer['event_id']}/rooms/" not in response.text


@pytest.mark.parametrize("page", ["rooms/", "team/", "caption-overlays/"])
@pytest.mark.anyio
async def test_admin_nav_is_complete_on_event_pages(organizer, page):
    async with get_session() as s:
        admin_user = await create_user(
            s,
            email="nav-pages-admin@test.com",
            display_name="Super Admin",
            password_hash="hash",
            is_admin=True,
        )
    cookies = {"user_token": create_user_token(user_id=admin_user.id, email=admin_user.email, is_admin=True)}
    async with client() as http:
        response = await http.get(f"/admin/events/{organizer['event_id']}/{page}", cookies=cookies)

    assert response.status_code == 200
    # Admins open Mission Control from each event, not from an Admin tab.
    assert 'href="/mission-control/"' not in response.text
    assert 'href="/admin/users/"' in response.text
    assert 'href="/admin/developer-accounts"' in response.text


@pytest.mark.parametrize("page", ["rooms/", "team/", "caption-overlays/"])
@pytest.mark.anyio
async def test_event_owner_event_pages_show_my_events_header(organizer, page):
    # The "My events" area has no header links (#766); the shared user menu and the
    # breadcrumb back to the event page (which opens Mission Control) replace them.
    async with client() as http:
        response = await http.get(f"/workspace/events/{organizer['event_id']}/{page}", cookies=organizer["cookies"])
        event_page = await http.get(f"/workspace/events/{organizer['event_id']}/", cookies=organizer["cookies"])

    assert response.status_code == 200
    assert '<span class="app-area app-area--events">My events</span>' in response.text
    assert 'data-user-menu-button' in response.text
    assert f'href="/workspace/events/{organizer["event_id"]}/"' in response.text.replace("'", '"')
    assert 'href="/admin/users/"' not in response.text
    assert 'href="/mission-control/shared-event/"' in event_page.text


@pytest.mark.anyio
async def test_workspace_api_uses_workspace_namespace(organizer):
    async with client() as http:
        response = await http.get(
            f"/workspace/api/events/{organizer['event_id']}/api-keys",
            cookies=organizer["cookies"],
        )
        legacy = await http.get(
            f"/admin/api/events/{organizer['event_id']}/api-keys",
            cookies=organizer["cookies"],
            follow_redirects=False,
        )

    assert response.status_code == 200
    assert response.json() == []
    assert legacy.status_code == 307
    assert legacy.headers["location"] == f"/workspace/api/events/{organizer['event_id']}/api-keys"


@pytest.mark.anyio
async def test_workspace_api_rejects_missing_csrf(organizer):
    async with AsyncClient(
        transport=ASGITransport(app=app),
        base_url="http://test",
    ) as http:
        response = await http.post(
            f"/workspace/api/events/{organizer['event_id']}/api-keys",
            json={"name": "test-key"},
            cookies=organizer["cookies"],
        )

    assert response.status_code == 403


@pytest.mark.anyio
async def test_workspace_mutation_routes_reject_missing_csrf(organizer):
    event_id = organizer["event_id"]

    paths = [
        ("POST", f"/workspace/events/{event_id}/rooms/"),
        ("POST", f"/workspace/api/events/{event_id}/api-keys"),
        ("POST", f"/workspace/events/{event_id}/members/"),
        ("POST", f"/workspace/events/{event_id}/team/add"),
        ("POST", f"/workspace/events/{event_id}/regenerate_join_code/"),
        ("POST", f"/workspace/events/{event_id}/api-settings"),
        ("POST", f"/workspace/events/{event_id}/delete"),
    ]

    async with AsyncClient(
        transport=ASGITransport(app=app),
        base_url="http://test",
    ) as http:
        for method, path in paths:
            response = await http.request(
                method,
                path,
                cookies=organizer["cookies"],
                follow_redirects=False,
            )

            assert response.status_code == 403, (
                f"Expected 403 for {method} {path} without CSRF token, got {response.status_code}: {response.text}"
            )


@pytest.mark.anyio
async def test_workspace_does_not_expose_system_admin_routes(organizer):
    async with client() as http:
        response = await http.get("/workspace/users/", cookies=organizer["cookies"])

    assert response.status_code == 404


@pytest.mark.anyio
async def test_event_owner_cannot_use_system_admin_actions(organizer):
    async with client() as http:
        response = await http.post("/admin/demo/regenerate", cookies=organizer["cookies"])

    assert response.status_code == 403


@pytest.mark.anyio
async def test_workspace_trailing_slash_redirect_stays_in_workspace(organizer):
    async with client() as http:
        response = await http.get(
            "/workspace/events",
            cookies=organizer["cookies"],
            follow_redirects=False,
        )

    assert response.status_code == 307
    assert response.headers["location"] == "http://test/workspace/events/"


@pytest.mark.anyio
async def test_organizer_navigation_points_to_workspace(organizer):
    async with client() as http:
        home = await http.get("/", cookies=organizer["cookies"])
        account = await http.get("/account", cookies=organizer["cookies"])
        my_events = await http.get("/workspace/", cookies=organizer["cookies"])

    assert home.status_code == 200
    assert 'href="/workspace/"' in home.text
    assert account.status_code == 200
    assert 'class="app-user-item" href="/workspace/"' in account.text
    assert f'href="/workspace/events/{organizer["event_id"]}/"' in my_events.text


@pytest.mark.anyio
async def test_unrelated_user_cannot_access_workspace_event(organizer):
    async with get_session() as session:
        user = await create_user(session, email="outsider@example.com", display_name="Outsider")
        outsider_cookie = {"user_token": create_user_token(user_id=user.id, email=user.email)}

    async with client() as http:
        response = await http.get(
            f"/workspace/events/{organizer['event_id']}/",
            cookies=outsider_cookie,
        )

    assert response.status_code == 403


@pytest.mark.anyio
async def test_event_owner_can_access_general_workspace_routes(organizer):
    async with client() as http:
        my_events = await http.get(
            "/workspace/",
            cookies=organizer["cookies"],
            follow_redirects=False,
        )
        setup = await http.get("/workspace/setup", cookies=organizer["cookies"])

    assert my_events.status_code == 200
    assert f'href="/workspace/events/{organizer["event_id"]}/" class="me-action">Manage event</a>' in my_events.text
    assert setup.status_code == 200


@pytest.mark.anyio
async def test_event_owner_cannot_manage_an_event_they_do_not_own(organizer):
    async with get_session() as session:
        other_event = await create_event(session, slug="other-event", display_name="Other Event")
        other_event_id = other_event.id

    async with client() as http:
        response = await http.get(
            f"/workspace/events/{other_event_id}/",
            cookies=organizer["cookies"],
        )

    assert response.status_code == 403


@pytest.mark.anyio
async def test_room_coordinator_cannot_access_event_owner_workspace(organizer):
    async with get_session() as session:
        room = await create_room(
            session,
            event_id=organizer["event_id"],
            display_name="Coordinator Room",
        )
        user = await create_user(session, email="coordinator@example.com", display_name="Coordinator")
        await set_room_membership(session, user_id=user.id, room_id=room.id, role="room_coordinator")
        coordinator_cookies = {"user_token": create_user_token(user_id=user.id, email=user.email)}

    async with client() as http:
        workspace_response = await http.get(
            f"/workspace/events/{organizer['event_id']}/",
            cookies=coordinator_cookies,
        )
        legacy_response = await http.get(
            f"/admin/events/{organizer['event_id']}/rooms/{room.id}/",
            cookies=coordinator_cookies,
            follow_redirects=False,
        )

    assert workspace_response.status_code == 403
    assert legacy_response.status_code == 200


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("path", "slug", "display_name"),
    [
        ("/workspace/events/", "quick-created", "Quick Created"),
        ("/workspace/setup", "wizard-created", "Wizard Created"),
    ],
)
async def test_workspace_event_creation_assigns_creator_ownership(organizer, path, slug, display_name):
    async with client() as http:
        response = await http.post(
            path,
            data={"slug": slug, "display_name": display_name},
            cookies=organizer["cookies"],
            headers={"X-CSRF-Token": organizer["cookies"]["admin_csrf"]},
            follow_redirects=False,
        )

    assert response.status_code == 303
    async with get_session() as session:
        event = await get_event_by_slug(session, slug)
        assert event is not None
        memberships = await list_memberships_for_event(session, event.id)
        assert any(
            membership.user_id == organizer["user_id"] and membership.role == "event_owner"
            for membership in memberships
        )

    async with client() as http:
        event_page = await http.get(f"/workspace/events/{event.id}/", cookies=organizer["cookies"])

    assert event_page.status_code == 200


@pytest.mark.anyio
async def test_room_coordinator_navigation_uses_mission_control(organizer):
    async with get_session() as session:
        room = await create_room(
            session,
            event_id=organizer["event_id"],
            display_name="Navigation Room",
        )
        user = await create_user(session, email="nav-coordinator@example.com", display_name="Navigation Coordinator")
        await set_event_membership(
            session,
            user_id=user.id,
            event_id=organizer["event_id"],
            role="room_coordinator",
        )
        await set_room_membership(session, user_id=user.id, room_id=room.id, role="room_coordinator")
        coordinator_cookies = {"user_token": create_user_token(user_id=user.id, email=user.email)}

    async with client() as http:
        home = await http.get("/", cookies=coordinator_cookies)
        account = await http.get("/account", cookies=coordinator_cookies)
        my_events = await http.get("/workspace/", cookies=coordinator_cookies)

    assert home.status_code == 200
    assert 'href="/mission-control/"' in home.text
    assert 'href="/workspace/"' not in home.text
    assert account.status_code == 200
    assert 'class="app-user-item" href="/workspace/"' in account.text
    assert 'href="/mission-control/shared-event/"' in my_events.text
    assert f'href="/workspace/events/{organizer["event_id"]}/"' not in my_events.text


@pytest.mark.anyio
async def test_mission_control_titles_name_the_brand_once(organizer):
    async with client() as http:
        event_list = await http.get("/mission-control/", cookies=organizer["cookies"])
        grid = await http.get("/mission-control/shared-event/", cookies=organizer["cookies"])

    assert event_list.status_code == 200
    assert "<title>Mission Control Events — Voxbento</title>" in event_list.text
    assert grid.status_code == 200
    assert "<title>Mission Control — Shared Event — Voxbento</title>" in grid.text


@pytest.mark.anyio
async def test_workspace_event_list_omits_coordinator_only_events(organizer):
    async with get_session() as session:
        coordinator_event = await create_event(
            session,
            slug="coordinator-only",
            display_name="Coordinator Only Event",
        )
        room = await create_room(session, event_id=coordinator_event.id, display_name="Coordinator Room")
        await set_room_membership(
            session,
            user_id=organizer["user_id"],
            room_id=room.id,
            role="room_coordinator",
        )

    async with client() as http:
        response = await http.get("/workspace/events/", cookies=organizer["cookies"])

    assert response.status_code == 200
    assert "Shared Event" in response.text
    assert "Coordinator Only Event" not in response.text


@pytest.mark.anyio
async def test_regular_user_navigation_omits_management_dashboard():
    async with get_session() as session:
        user = await create_user(session, email="regular@example.com", display_name="Regular User")
        regular_cookies = {"user_token": create_user_token(user_id=user.id, email=user.email)}

    async with client() as http:
        home = await http.get("/", cookies=regular_cookies)
        account = await http.get("/account", cookies=regular_cookies)

    assert home.status_code == 200
    assert 'href="/workspace/"' not in home.text
    assert 'href="/admin/"' not in home.text
    assert 'href="/mission-control/"' not in home.text
    assert '<span class="max-sm:hidden">Dashboard</span>' not in home.text
    assert 'href="/account"' in home.text
    assert account.status_code == 200
    menu_html = account.text.split('<nav aria-label="User menu">')[1].split("</nav>")[0]
    assert [
        label
        for label in ("My events", "Account", "Developer API", "Admin", "Logout")
        if f"<span>{label}</span>" in menu_html
    ] == [
        "My events",
        "Account",
        "Logout",
    ]


@pytest.mark.anyio
async def test_admin_token_navigation_points_to_admin():
    async with get_session() as s:
        admin_user = await create_user(
            s,
            email="nav_superadmin@test.com",
            display_name="Super Admin",
            password_hash="hash",
            is_admin=True,
        )
    cookies = {"user_token": create_user_token(user_id=admin_user.id, email=admin_user.email, is_admin=True)}

    async with client() as http:
        home = await http.get("/", cookies=cookies)

    assert home.status_code == 200
    assert 'href="/admin/"' in home.text
    assert '<span class="max-sm:hidden">Dashboard</span>' in home.text


@pytest.mark.anyio
async def test_workspace_attendance_page_loads_with_and_without_trailing_slash(organizer):
    async with AsyncClient(
        transport=ASGITransport(app=app),
        base_url="http://test",
        cookies=organizer["cookies"],
        headers={"X-CSRF-Token": organizer["cookies"]["admin_csrf"]},
    ) as http:
        for path in (
            f"/workspace/events/{organizer['event_id']}/attendance",
            f"/workspace/events/{organizer['event_id']}/attendance/",
        ):
            response = await http.get(path, follow_redirects=True)
            assert response.status_code == 200
            assert "Interpreter attendance" in response.text


@pytest.mark.anyio
async def test_legacy_admin_attendance_url_redirects_owner(organizer):
    async with client() as http:
        for path, expected_target in (
            (
                f"/admin/events/{organizer['event_id']}/attendance",
                f"/workspace/events/{organizer['event_id']}/attendance",
            ),
            (
                f"/admin/events/{organizer['event_id']}/attendance/",
                f"/workspace/events/{organizer['event_id']}/attendance/",
            ),
        ):
            response = await http.get(path, cookies=organizer["cookies"], follow_redirects=False)
            assert response.status_code == 307
            assert response.headers["location"] == expected_target


@pytest.mark.anyio
async def test_workspace_attendance_export_download(organizer):
    async with client() as http:
        response = await http.get(
            f"/workspace/events/{organizer['event_id']}/attendance/export",
            cookies=organizer["cookies"],
        )
        assert response.status_code == 200
        assert "text/csv" in response.headers.get("content-type", "")
        assert "Interpreter" in response.text
