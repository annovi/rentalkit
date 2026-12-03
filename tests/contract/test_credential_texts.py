"""What the owner is told when the platform does not accept the credentials, or accepts
them and does not let them do something. The advice must not lead in a circle."""

from __future__ import annotations

import httpx
import pytest
import respx
from typer.testing import CliRunner

from rentalkit import cli
from rentalkit.errors import AuthError, BackendError, WriteError
from rentalkit.secrets import HOSPITABLE_PAT

from .harness import HARNESSES, HospitableHarness

HOSP = HospitableHarness.base
runner = CliRunner()


@pytest.fixture
def router():
    with respx.mock(assert_all_called=False) as mock:
        yield mock


@pytest.mark.parametrize("name", sorted(HARNESSES))
def test_a_failed_credential_check_names_the_remedy_and_not_itself(name, router) -> None:
    h = HARNESSES[name]()
    h.auth(router, accepted=False)
    status = h.backend().check_auth()
    assert not status.ok
    assert "auth status" not in status.detail, "that is the command that prints this"
    assert "`rentalkit auth setup" in status.detail


def test_auth_status_with_a_revoked_token_says_how_to_store_a_new_one(
        router, tmp_path, monkeypatch) -> None:
    config = tmp_path / "config.toml"
    config.write_text(
        f'backend = "hospitable"\ndocs_dir = "{tmp_path}/docs"\n'
        f'db_path = "{tmp_path}/db/r.db"\ntemplates_dir = "{tmp_path}/templates"\n')
    monkeypatch.setenv("RENTALKIT_CONFIG", str(config))
    monkeypatch.setenv("COLUMNS", "250")
    monkeypatch.chdir(tmp_path)
    h = HospitableHarness()
    backend = h.backend()
    monkeypatch.setattr(cli, "build_backend", lambda config, secrets, name=None: backend)
    monkeypatch.setattr(cli, "default_secrets", lambda: h.secrets)
    h.auth(router, accepted=False)
    result = runner.invoke(cli.app, ["auth", "status"])
    assert result.exit_code == 1
    assert ("hospitable rejected the credentials (HTTP 401) on GET /properties "
            "(Unauthenticated.). Store new ones with `rentalkit auth setup`.") in result.output
    assert "auth status" not in result.output


def test_hospitable_a_write_the_token_may_not_make_asks_for_write_access(router) -> None:
    """A token that may only read is accepted by the check and refused at a write: that
    is not a rejected token, and the check would only say that it is valid."""
    h = HospitableHarness()
    h.auth(router)
    refusal = httpx.Response(403, json={"message": "This action is unauthorized."})
    router.post(f"{HOSP}/reservations/{h.r1_id}/messages").mock(return_value=refusal)
    backend = h.backend()
    assert backend.check_auth().ok
    with pytest.raises(AuthError) as refused:
        backend.send_message(h.r1_id, "See you soon")
    text = str(refused.value)
    assert text == (
        "hospitable accepts the credentials but does not let them do this (HTTP 403 on POST "
        f"/reservations/{h.r1_id}/messages (This action is unauthorized.)). A write needs "
        "credentials with write access: create them and store them with `rentalkit auth "
        "setup`.")
    assert "rejected" not in text and "auth status" not in text
    assert not isinstance(refused.value, WriteError)


def test_hospitable_a_login_the_platform_rejects_says_what_may_be_wrong_with_the_token(
        router) -> None:
    h = HospitableHarness()
    h.auth(router, accepted=False)
    with pytest.raises(AuthError) as rejected:
        h.backend().login({"pat": "wrong"})
    assert str(rejected.value) == (
        "hospitable rejected the credentials (HTTP 401) on GET /properties (Unauthenticated.). "
        "The token is mistyped or expired, or it is limited to network addresses that this "
        "computer is not one of. Create a Personal Access Token with read and write "
        "permissions in Hospitable (Apps > API access > Access tokens), then run `rentalkit "
        "auth setup --backend hospitable`.")


def test_hospitable_a_login_with_a_token_that_lacks_a_permission_does_not_call_it_mistyped(
        router) -> None:
    """HTTP 403: the platform knows the token. The text said in one breath that the
    credentials are accepted and that the token is mistyped or expired, and it named the
    command twice."""
    h = HospitableHarness()
    router.get(f"{HOSP}/properties").mock(return_value=httpx.Response(
        403, json={"message": "This action is unauthorized."}))
    with pytest.raises(AuthError) as refused:
        h.backend().login({"pat": "may-read-nothing"})
    text = str(refused.value)
    assert text == (
        "hospitable accepts the credentials but does not let them do this (HTTP 403 on GET "
        "/properties (This action is unauthorized.)). Create a Personal Access Token with "
        "read and write permissions in Hospitable (Apps > API access > Access tokens), then "
        "run `rentalkit auth setup --backend hospitable`.")
    assert text.count("rentalkit auth setup") == 1
    assert "mistyped" not in text and "expired" not in text
    assert h.secrets.get(HOSPITABLE_PAT) is None, "a token that cannot read is not kept"


def test_hospitable_a_login_without_a_token_says_once_how_to_create_one(router) -> None:
    """Nothing was sent, so nothing is mistyped or expired, and the help is not said twice."""
    h = HospitableHarness()
    with pytest.raises(AuthError) as missing:
        h.backend().login({"pat": "   "})
    assert str(missing.value) == (
        "No Hospitable token stored. Create a Personal Access Token with read and write "
        "permissions in Hospitable (Apps > API access > Access tokens), then run `rentalkit "
        "auth setup --backend hospitable`.")


def test_hospitable_a_reply_whose_answer_was_lost_says_to_look_before_sending_again(
        router) -> None:
    h = HospitableHarness()
    send = router.post(f"{HOSP}/reservations/{h.r1_id}/messages").mock(
        side_effect=httpx.ReadTimeout("no answer"))
    with pytest.raises(WriteError) as failed:
        h.backend().send_message(h.r1_id, "See you soon")
    assert str(failed.value) == (
        "network error talking to hospitable (ReadTimeout). The request had been sent and may "
        "have been carried out: look on hospitable before you repeat it.")
    assert send.call_count == 1, "not sent a second time by the client"

    send.mock(side_effect=httpx.ConnectError("no route"))
    with pytest.raises(BackendError) as unsent:
        h.backend().send_message(h.r1_id, "See you soon")
    assert str(unsent.value) == "network error talking to hospitable (ConnectError)"
    assert not isinstance(unsent.value, WriteError), "it never left: sending again is safe"
