"""#4942: an action that is saved as another user must give the caller's own session back, whole.

``secure_user_context`` put back the user and the sid, but the session got another CSRF token, so the
next action on a page that was already open failed with "Invalid Request".

``TestSessionKept4942`` works on a REAL session (``frappe.sessions.Session``: a Sessions row and its
Redis copy). ``TestTwoRequestsWithOneToken4942`` sends real requests through ``frappe.app.application``
in a subprocess, because that re-inits ``frappe.local`` for every request.
"""

import json
import os
import subprocess
import sys
import textwrap
import threading
from types import SimpleNamespace

import frappe
from frappe.auth import CookieManager, LoginManager
from frappe.sessions import Session, clear_sessions
from frappe.utils import CallbackManager, add_to_date, get_bench_path, now

from verenigingen.tests.fixtures.enhanced_test_factory import EnhancedTestCase
from verenigingen.utils.secure_operations import secure_user_context, secure_user_context_with_validation
from verenigingen.utils.service_user import restoring_session_user

WHY = "Session test for issue 4942"


class TestSessionKept4942(EnhancedTestCase):
    def setUp(self):
        super().setUp()
        tag = frappe.generate_hash(length=8)
        self.caller = self.create_test_user_with_roles(
            email=f"caller-{tag}@example.com", roles=["Verenigingen Member"]
        ).name
        self.other = self.create_test_user_with_roles(
            email=f"other-{tag}@example.com", roles=["Verenigingen Staff"]
        ).name

        local = frappe.local
        names = ("session", "session_obj", "request", "request_ip", "cookie_manager", "login_manager", "lang")
        before = {name: getattr(local, name) for name in names if hasattr(local, name)}
        self.addCleanup(self._put_locals_back, names, before)
        self.addCleanup(self._end_sessions)

        local.request = None
        local.request_ip = "127.0.0.1"
        local.cookie_manager = CookieManager()
        self.session_obj = self._log_in(self.caller)
        local.session.data.update(
            {
                "csrf_token": "token-4942",
                "session_end": add_to_date(now(), days=1) + "+00:00",
                "impersonated_by": "auditor@example.com",
                "last_updated": now(),
            }
        )
        self.session_obj.update(force=True)
        local.lang = "nl"

    @staticmethod
    def _put_locals_back(names, before):
        for name in names:
            if name in before:
                setattr(frappe.local, name, before[name])
            elif hasattr(frappe.local, name):
                delattr(frappe.local, name)
        frappe.set_user(before["session"].user)

    def _end_sessions(self):
        for user in (self.caller, self.other):
            clear_sessions(user, force=True)

    @staticmethod
    def _log_in(user):
        """What LoginManager.make_session does."""
        # Mock justified: Infrastructure - the login of a request, made with Frappe's own Session class
        frappe.local.session_obj = Session(user=user, full_name="Caller", user_type="System User")
        # Mock justified: Infrastructure - the login of a request, as in LoginManager.make_session
        frappe.local.session = frappe.local.session_obj.data
        return frappe.local.session_obj

    @staticmethod
    def _start_request():
        after_response = CallbackManager()
        # Mock justified: Infrastructure - a request, of which only the work after the response is used
        frappe.local.request = SimpleNamespace(after_response=after_response, cookies={}, headers={})
        return after_response

    def _end_sessions_on_another_connection(self):
        site = frappe.local.site

        def end():
            frappe.init(site)
            frappe.connect()
            try:
                clear_sessions(self.caller, force=True)
            finally:
                frappe.destroy()

        thread = threading.Thread(target=end)
        thread.start()
        thread.join(30)
        self.assertFalse(thread.is_alive())

    def _stored_at(self):
        return frappe.db.sql("select lastupdate from tabSessions where sid=%s", self.session_obj.sid_hash)

    def _state(self):
        session = frappe.local.session
        return {"user": session.user, "sid": session.sid, "data": dict(session.data), "lang": frappe.local.lang}

    def _stored(self):
        """(user, data) as the next request reads them: from the database, and from Redis."""
        row = frappe.db.sql(
            "select user, sessiondata from tabSessions where sid=%s", self.session_obj.sid_hash, as_dict=True
        )
        cached = frappe.cache.hget("session", self.session_obj.sid_hash)
        return (row[0].user, json.loads(row[0].sessiondata)) if row else None, cached

    def _assert_stored_session_is_the_callers(self):
        in_db, in_redis = self._stored()
        self.assertEqual(in_db[0], self.caller)
        for data in (in_db[1], in_redis):
            self.assertEqual(data.get("csrf_token"), "token-4942")
            self.assertEqual(data.get("user_type"), "System User")
            self.assertEqual(data.get("user"), self.caller)
            self.assertIn("session_end", data)
            self.assertNotIn(self.other, json.dumps(data, default=str))

    def test_the_session_is_the_same_after_the_switch(self):
        before = self._state()
        data = frappe.local.session.data

        with secure_user_context(self.other, WHY):
            self.assertEqual(frappe.session.user, self.other)
            self.assertFalse(frappe.session.data.get("csrf_token"), "the other user has no token of the caller")
            # Mock justified: Infrastructure - state of the request, no code is replaced
            frappe.local.lang = "de"

        self.assertEqual(self._state(), before)
        self.assertIs(frappe.local.session.data, data)
        self.session_obj.update(force=True)  # what frappe.app does after the response
        self._assert_stored_session_is_the_callers()

    def test_the_session_is_the_same_after_an_error_and_a_rollback(self):
        before = self._state()

        with self.assertRaises(ZeroDivisionError):
            with secure_user_context(self.other, WHY):
                frappe.db.rollback()
                raise ZeroDivisionError

        self.assertEqual(self._state(), before)
        self._assert_stored_session_is_the_callers()

    def test_a_refused_switch_inside_a_switch_keeps_both_sessions(self):
        before = self._state()

        with secure_user_context(self.other, WHY):
            with self.assertRaises(frappe.PermissionError):
                with secure_user_context_with_validation("Administrator", WHY):
                    self.fail("a switch inside a switch is refused")
            self.assertEqual(frappe.session.user, self.other)

        self.assertEqual(self._state(), before)

    def test_a_refused_target_user_keeps_the_session(self):
        before = self._state()

        with self.assertRaises(frappe.ValidationError):
            with secure_user_context("nobody-4942@example.com", WHY):
                self.fail("an unknown user is refused")

        self.assertEqual(self._state(), before)

    def test_the_caller_keeps_no_rights_of_the_other_user(self):
        frappe.set_user(self.caller)
        own_roles = set(frappe.get_roles())
        self.assertFalse(frappe.has_permission("Donor", "create"))

        with secure_user_context(self.other, WHY):
            self.assertIn("Verenigingen Staff", frappe.get_roles())
            self.assertTrue(frappe.has_permission("Donor", "create"))
            self.assertIn("Donor", frappe.get_user().get_can_read())
            # some helpers put only the name back, which leaves the caches of the other user
            # Mock justified: Infrastructure - state of the request, no code is replaced
            frappe.local.session.user = self.caller

        self.assertEqual(set(frappe.get_roles()), own_roles)
        self.assertFalse(frappe.has_permission("Donor", "create"))
        self.assertEqual(frappe.get_user().name, self.caller)

    def test_a_session_that_was_ended_during_the_switch_stays_ended(self):
        """The session is an hour old, because update() leaves a fresh one alone."""
        # Mock justified: Infrastructure - age of the test's own session
        frappe.local.session.data.last_updated = add_to_date(now(), hours=-1)

        with secure_user_context(self.other, WHY):
            clear_sessions(self.caller, force=True)

        self.assertEqual(frappe.session.user, self.caller)
        self.session_obj.update()
        in_db, in_redis = self._stored()
        self.assertIsNone(in_db)
        self.assertNotIn("user", in_redis or {})

    def test_a_login_during_the_switch_counts(self):
        with secure_user_context(self.other, WHY):
            new = self._log_in("Administrator")
            sid, data = new.sid, dict(new.data.data)
            self.addCleanup(frappe.sessions.delete_session, sid=sid)
            frappe.set_user(self.other)

        self.assertIs(frappe.local.session, new.data)
        self.assertEqual((frappe.session.user, frappe.session.sid), ("Administrator", sid))
        self.assertNotEqual(sid, self.session_obj.sid)
        self.assertEqual(data["user"], "Administrator")

    def test_a_logout_during_the_switch_counts(self):
        manager = LoginManager.__new__(LoginManager)
        manager.user = manager.info = manager.full_name = manager.user_type = None

        with secure_user_context(self.other, WHY):
            manager.login_as_guest()  # the last step of LoginManager.logout in a request

        self.assertEqual((frappe.session.user, frappe.session.sid), ("Guest", "Guest"))

    def test_a_replaced_session_does_not_leave_its_user(self):
        """Not a login: frappe.connect() sets Administrator on a new session object."""
        with secure_user_context(self.other, WHY):
            # Mock justified: Infrastructure - state of the request, as frappe.connect() leaves it
            frappe.local.session = frappe._dict(user="Administrator", sid="Administrator", data=frappe._dict())

        self.assertEqual((frappe.session.user, frappe.session.sid), (self.caller, self.session_obj.sid))
        self.assertEqual(frappe.session.data.csrf_token, "token-4942")

    def test_a_token_made_during_the_switch_does_not_replace_the_callers(self):
        """A secured endpoint called inside the switch makes a token and stores it under the caller's sid."""
        after_response = self._start_request()

        with secure_user_context(self.other, WHY):
            # Mock justified: Infrastructure - what frappe.sessions.generate_csrf_token does
            frappe.session.data.csrf_token = "token-of-the-switch"
            self.session_obj.update(force=True)
            frappe.set_user(self.other)
        self.assertEqual(self._stored()[0][1]["csrf_token"], "token-of-the-switch", "precondition")

        after_response.run()
        self._assert_stored_session_is_the_callers()

    def test_a_caller_without_a_token_keeps_the_one_made_during_the_switch(self):
        """The page can get its token after the first action. The whole session is stored with it."""
        del frappe.local.session.data["csrf_token"]
        self.session_obj.update(force=True)
        after_response = self._start_request()

        with secure_user_context(self.other, WHY):
            # Mock justified: Infrastructure - what frappe.sessions.generate_csrf_token does
            frappe.session.data.csrf_token = "token-of-the-switch"
            self.session_obj.update(force=True)
        after_response.run()

        self.assertEqual(frappe.session.data.csrf_token, "token-of-the-switch")
        for data in (self._stored()[0][1], self._stored()[1]):
            self.assertEqual(data.get("csrf_token"), "token-of-the-switch")
            self.assertEqual((data.get("user"), data.get("user_type")), (self.caller, "System User"))

    def test_an_untouched_session_is_not_stored_again(self):
        after_response = self._start_request()
        before = self._stored_at()

        with secure_user_context(self.other, WHY):
            pass
        after_response.run()

        self.assertEqual(self._stored_at(), before)

    def test_two_switches_in_one_request_are_checked_once(self):
        after_response = self._start_request()

        for _switch in range(2):
            with secure_user_context(self.other, WHY):
                pass

        self.assertEqual(len(after_response), 1)

    def test_a_session_ended_on_another_connection_stays_ended(self):
        """Also for the callers of restoring_session_user itself (webhooks, the audit trail)."""
        after_response = self._start_request()
        self._stored()  # this transaction has now read the session

        with restoring_session_user():
            frappe.set_user(self.other)
            self._end_sessions_on_another_connection()
        in_redis = []

        def update():  # frappe.app puts Session.update in the queue when the request is done
            self.session_obj.update(force=True)
            in_redis.append(self._stored()[1])

        after_response.add(update)
        after_response.run()

        self.assertNotIn("user", in_redis[0])
        self.assertEqual(self._stored(), (None, None))

    def test_a_later_login_in_the_same_request_is_left_alone(self):
        after_response = self._start_request()
        with secure_user_context(self.other, WHY):
            pass
        self._end_sessions_on_another_connection()
        new = self._log_in("Administrator")
        self.addCleanup(frappe.sessions.delete_session, sid=new.sid)
        data = new.data.data

        after_response.run()

        self.assertIs(frappe.local.session.data, data)

    def test_a_later_switch_in_the_same_request_is_not_stored(self):
        after_response = self._start_request()
        with secure_user_context(self.other, WHY):
            pass
        frappe.set_user(self.other)

        after_response.run()

        self._assert_stored_session_is_the_callers()

    def test_an_api_user_gets_the_same_session_back(self):
        """An API key: the request starts as a visitor, and set_user makes it the user of the key."""
        self._log_in("Guest")
        frappe.set_user(self.caller)
        frappe.session.data["marker"] = "kept"
        before = self._state()

        with secure_user_context(self.other, WHY):
            self.assertEqual(frappe.session.user, self.other)

        self.assertEqual(self._state(), before)

    def test_without_a_login_the_session_is_also_the_same(self):
        """A background job (sid = username) and a visitor (Guest)."""
        for user in ("Administrator", "Guest"):
            with self.subTest(user=user):
                frappe.set_user(user)
                # Mock justified: Infrastructure - data of the test's own session
                frappe.session.data.marker = "kept"
                before = self._state()

                with secure_user_context(self.other, WHY):
                    self.assertEqual(frappe.session.user, self.other)

                self.assertEqual(self._state(), before)

    def test_the_session_of_a_visitor_is_the_same(self):
        """In a request a visitor has a Session object too, but it is not stored anywhere."""
        self._log_in("Guest")
        before = self._state()
        self.assertTrue(before["data"], "precondition")

        with secure_user_context(self.other, WHY):
            self.assertEqual(frappe.session.user, self.other)

        self.assertEqual(self._state(), before)


SCRIPT = textwrap.dedent(
    """
    import json, re, threading
    from unittest import mock
    import frappe
    import frappe.app
    from frappe.sessions import Session, clear_sessions, hash_sid
    from frappe.utils import add_to_date, now
    from werkzeug.test import Client
    from verenigingen.utils import secure_operations

    SITE, STAFF, PASSWORD, DAYS = {site!r}, {staff!r}, {password!r}, {days!r}
    WHO = "frappe.auth.get_logged_user"
    SNAPSHOT = (
        "verenigingen.verenigingen.doctype.membership_analytics_snapshot"
        ".membership_analytics_snapshot.create_snapshot"
    )

    def post(client, method, data, token=None):
        headers = {{"X-Frappe-Site-Name": SITE, "Accept": "application/json"}}
        if token:
            headers["X-Frappe-CSRF-Token"] = token
        response = client.post("/api/method/" + method, data=data, headers=headers, buffered=True)
        return [response.status_code, response.get_data(as_text=True)[:400]]

    def page(client):
        html = client.get("/desk", headers={{"X-Frappe-Site-Name": SITE}}, buffered=True).get_data(as_text=True)
        return re.search(r'csrf_token = "([0-9a-f]+)"', html).group(1)

    def connected(work):
        frappe.init(SITE)
        frappe.connect()
        try:
            work()
            frappe.db.commit()
        finally:
            frappe.destroy()

    def meanwhile(work):
        errors = []

        def run():
            try:
                work()
            except Exception as e:
                errors.append(repr(e))

        thread = threading.Thread(target=run)
        thread.start()
        thread.join(60)
        assert not thread.is_alive() and not errors, errors

    def make_an_hour_old(sid):
        stored_as = hash_sid(sid)
        data = frappe.cache.hget("session", stored_as)
        data["last_updated"] = add_to_date(now(), hours=-1)
        frappe.cache.hset("session", stored_as, data)
        frappe.db.sql("update tabSessions set sessiondata=%s where sid=%s", (frappe.as_json(data), stored_as))

    def two_requests(day, event=None, before_the_store=False, afterwards=None):
        "Log in, save a snapshot, ask who is logged in. `event` happens on another connection meanwhile."
        client, out, happened = Client(frappe.app.application), {{}}, []
        out["login"] = post(client, "login", {{"usr": STAFF, "pwd": PASSWORD}})
        token = page(client)
        sid = client.get_cookie("sid").value
        out["wrong_before"] = post(client, WHO, {{}}, "wrong")
        connected(lambda: make_an_hour_old(sid))

        def same_browser():
            other = Client(frappe.app.application)
            other.set_cookie("sid", sid)
            return other

        def once():
            if event and not happened:
                happened.append(1)
                meanwhile(lambda: event(same_browser, token, sid))

        real_save, real_update = secure_operations._execute_document_operation, Session.update

        def save(*args, **kwargs):
            if not before_the_store:
                once()
            return real_save(*args, **kwargs)

        def update(self, force=False):
            if before_the_store:
                once()
            return real_update(self, force)

        with mock.patch.object(secure_operations, "_execute_document_operation", save), mock.patch.object(
            Session, "update", update
        ):
            out["action"] = post(client, SNAPSHOT, {{"snapshot_type": "Daily", "specific_date": day}}, token)
        out["happened"] = len(happened)
        if afterwards:
            connected(afterwards)
        browser = same_browser()
        out["next"] = post(browser, WHO, {{}}, token)
        out["wrong_after"] = post(browser, WHO, {{}}, "wrong")
        if out["next"][0] == 200:
            out["same_token_on_next_page"] = page(browser) == token
        return out

    def log_out(same_browser, token, sid):
        assert post(same_browser(), "logout", {{}}, token)[0] == 200

    def log_out_everywhere(same_browser, token, sid):
        connected(lambda: clear_sessions(STAFF, force=True))

    def disable(same_browser, token, sid):
        def work():
            user = frappe.get_doc("User", STAFF)
            user.enabled = 0
            user.save()

        connected(work)

    def enable():
        user = frappe.get_doc("User", STAFF)
        user.enabled = 1
        user.save()

    def empty_redis(same_browser, token, sid):
        connected(lambda: frappe.cache.hdel("session", hash_sid(sid)))

    out = {{
        "nothing": two_requests(DAYS[0]),
        "redis_emptied": two_requests(DAYS[1], empty_redis),
        "redis_emptied_before_the_store": two_requests(DAYS[2], empty_redis, True),
        "logout": two_requests(DAYS[3], log_out),
        "logout_before_the_store": two_requests(DAYS[4], log_out, True),
        "logout_everywhere": two_requests(DAYS[5], log_out_everywhere),
        "disabled": two_requests(DAYS[6], disable, afterwards=enable),
    }}
    print("RESULT" + json.dumps(out))
    """
)


class TestTwoRequestsWithOneToken4942(EnhancedTestCase):
    """Staff may ask for a snapshot of the analytics but may not create one, so it is saved as the
    configured system user."""

    DAYS = tuple(f"2001-02-{day:02}" for day in range(1, 8))
    SNAPSHOT = "Membership Analytics Snapshot"

    def setUp(self):
        super().setUp()
        self._create_committed_users()

    def _create_committed_users(self):
        """Committed, because the requests run in another process. _cleanup_stored_rows undoes the setting
        and the snapshot; the base class deletes the users."""
        from frappe.utils.password import update_password

        from verenigingen.setup.role_profile_setup import assign_role_profile_to_user

        tag = frappe.generate_hash(length=8)
        self.password = "Zq9!" + frappe.generate_hash(length=20)
        self.staff = self.create_test_user_with_roles(
            email=f"staff-{tag}@example.com", roles=["Verenigingen Staff"]
        ).name
        assign_role_profile_to_user(self.staff, "Verenigingen Staff")
        update_password(self.staff, self.password)
        self.creator = self.create_test_user_with_roles(
            email=f"creator-{tag}@example.com", roles=["Verenigingen Administrator"]
        ).name
        previous = frappe.db.get_single_value("Verenigingen Settings", "creation_user")
        self.addCleanup(self._cleanup_stored_rows, previous)
        frappe.db.delete(self.SNAPSHOT, {"snapshot_date": ["in", self.DAYS]})
        frappe.db.set_single_value("Verenigingen Settings", "creation_user", self.creator)
        frappe.db.commit()

    def _cleanup_stored_rows(self, previous):
        frappe.db.rollback()
        frappe.db.set_single_value("Verenigingen Settings", "creation_user", previous)
        frappe.db.delete(self.SNAPSHOT, {"snapshot_date": ["in", self.DAYS]})
        clear_sessions(self.staff, force=True)
        frappe.db.commit()

    def test_two_requests_with_one_token(self):
        script = SCRIPT.format(
            site=frappe.local.site, staff=self.staff, password=self.password, days=self.DAYS
        )
        result = subprocess.run(
            [sys.executable, "-c", script],
            cwd=os.path.join(get_bench_path(), "sites"),
            capture_output=True,
            text=True,
            timeout=300,
        )
        lines = [line for line in result.stdout.splitlines() if line.startswith("RESULT")]
        self.assertTrue(lines, result.stdout[-2000:] + result.stderr[-2000:])
        results = json.loads(lines[-1][len("RESULT") :])

        for name, out in results.items():
            with self.subTest(precondition=name):
                self.assertEqual(out["login"][0], 200, out["login"])
                self.assertEqual(out["wrong_before"][0], 400, "control: this site checks the token")
                self.assertEqual(out["action"][0], 200, out["action"])
                self.assertEqual(out["happened"], name != "nothing")
        for name in ("nothing", "redis_emptied", "redis_emptied_before_the_store"):
            with self.subTest(the_token_still_works=name):
                out = results.pop(name)
                self.assertEqual(out["next"][0], 200, out["next"])
                self.assertIn(self.staff, out["next"][1])
                self.assertEqual(out["wrong_after"][0], 400)
                self.assertTrue(out["same_token_on_next_page"])
        for name, out in results.items():
            with self.subTest(the_session_stays_ended=name):
                self.assertIn(out["next"][0], (401, 403), out["next"])
        frappe.db.rollback()
        owners = frappe.get_all(self.SNAPSHOT, {"snapshot_date": ["in", self.DAYS]}, pluck="owner")
        self.assertEqual(owners, [self.creator] * len(self.DAYS))
