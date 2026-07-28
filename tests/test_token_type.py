"""The usage-report API only accepts fine-grained tokens; make sure we enforce it."""

from __future__ import annotations

import pytest

from app.config import (
    REJECTED_TOKEN_KINDS,
    SUPPORTED_TOKEN_KINDS,
    Settings,
    TokenTypeError,
    classify_token,
    ensure_supported_token,
)


@pytest.mark.parametrize(
    "token, kind",
    [
        ("github_pat_11ABCDE_xyz", "fine_grained"),
        ("ghp_16CharsOfClassic", "classic"),
        ("gho_oauthfromghcli", "oauth"),
        ("ghu_appuseraccess", "app_user"),
        ("ghs_appinstallation", "app_installation"),
        ("ghr_refreshtoken", "refresh"),
        ("some-opaque-value", "unknown"),
    ],
)
def test_classify_token_by_prefix(token, kind):
    assert classify_token(token).kind == kind


def test_missing_token_is_its_own_kind():
    for value in ("", "   ", None):
        info = classify_token(value)
        assert info.kind == "missing"
        assert info.supported is False


def test_fine_grained_is_supported_and_silent():
    info = classify_token("github_pat_abc")
    assert info.supported is True
    assert info.rejected is False
    # Nothing to warn about, so the UI shows no banner.
    assert info.message == ""


@pytest.mark.parametrize("token", ["ghp_classic", "gho_oauth", "ghr_refresh"])
def test_known_bad_types_are_rejected_with_guidance(token):
    info = classify_token(token)
    assert info.rejected is True
    assert info.supported is False
    assert "fine-grained" in info.message
    assert "github.com/settings/personal-access-tokens/new" in info.message


@pytest.mark.parametrize("token", ["ghu_appuser", "ghs_install", "mystery"])
def test_uncertain_types_warn_but_are_allowed(token):
    info = classify_token(token)
    assert info.rejected is False
    assert info.supported is False
    assert info.message  # advisory, not fatal
    assert ensure_supported_token(token) is not None


def test_ensure_raises_for_classic_pat():
    with pytest.raises(TokenTypeError) as excinfo:
        ensure_supported_token("ghp_classic")
    assert "only accepts fine-grained" in str(excinfo.value)
    assert "ALLOW_UNSUPPORTED_TOKEN" in str(excinfo.value)


def test_ensure_raises_when_token_missing():
    with pytest.raises(TokenTypeError):
        ensure_supported_token("")


def test_escape_hatch_allows_classic_pat():
    info = ensure_supported_token("ghp_classic", allow_unsupported=True)
    assert info.kind == "classic"
    assert info.rejected is True


def test_settings_helpers_follow_the_allow_flag():
    # One token now drives billing, seats and SCIM, so the gate is off by default.
    relaxed = Settings(token="ghp_classic")
    assert relaxed.token_info().kind == "classic"
    assert relaxed.require_supported_token().kind == "classic"

    blocked = Settings(token="ghp_classic", allow_unsupported_token=False)
    with pytest.raises(TokenTypeError):
        blocked.require_supported_token()

    good = Settings(token="github_pat_abc")
    assert good.require_supported_token().supported is True


def test_settings_reads_allow_flag_from_env(monkeypatch):
    monkeypatch.delenv("STRICT_TOKEN_CHECK", raising=False)
    monkeypatch.setenv("GITHUB_TOKEN", "ghp_classic")
    monkeypatch.setenv("ALLOW_UNSUPPORTED_TOKEN", "true")
    assert Settings.from_env().allow_unsupported_token is True
    monkeypatch.setenv("ALLOW_UNSUPPORTED_TOKEN", "false")
    assert Settings.from_env().allow_unsupported_token is False


def test_token_check_is_relaxed_by_default_and_strict_on_request(monkeypatch):
    monkeypatch.delenv("ALLOW_UNSUPPORTED_TOKEN", raising=False)
    monkeypatch.delenv("STRICT_TOKEN_CHECK", raising=False)
    monkeypatch.setenv("GITHUB_TOKEN", "ghp_classic")
    assert Settings.from_env().allow_unsupported_token is True

    monkeypatch.setenv("STRICT_TOKEN_CHECK", "true")
    strict = Settings.from_env()
    assert strict.allow_unsupported_token is False
    with pytest.raises(TokenTypeError):
        strict.require_supported_token()


def test_kind_sets_do_not_overlap():
    assert not (SUPPORTED_TOKEN_KINDS & REJECTED_TOKEN_KINDS)


def test_as_dict_is_json_friendly():
    payload = classify_token("ghp_classic").as_dict()
    assert set(payload) == {"kind", "label", "supported", "rejected", "message"}
    assert payload["rejected"] is True
