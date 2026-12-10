import pytest

from f_offbook.errors import (
    AuthenticationLost,
    InvalidProfileUrl,
    SecurityChallenge,
)
from f_offbook.facebook import (
    AccountIdentity,
    canonicalize_profile_url,
    check_session_url,
    friends_list_url,
    link_shape,
    parse_displayed_count,
    same_account,
    validate_facebook_url,
)


@pytest.mark.parametrize(
    ("url", "canonical", "platform_id"),
    [
        ("https://www.facebook.com/profile.php?id=100012345", None, "100012345"),
        ("https://facebook.com/profile.php?id=100012345&ref=x&sk=friends#a", None, "100012345"),
        ("https://www.facebook.com/profile.php/?id=100012345", None, "100012345"),
        ("https://www.facebook.com/100012345/", None, "100012345"),
        (
            "https://www.facebook.com/Jane.Doe/?ref=tn_tnmn#x",
            "https://www.facebook.com/jane.doe",
            None,
        ),
        ("https://FACEBOOK.com/jane.doe///", "https://www.facebook.com/jane.doe", None),
    ],
)
def test_canonicalization(url: str, canonical: str | None, platform_id: str | None) -> None:
    profile = canonicalize_profile_url(url)
    assert profile.platform_id == platform_id
    expected = canonical or f"https://www.facebook.com/profile.php?id={platform_id}"
    assert profile.url == expected


@pytest.mark.parametrize(
    "url",
    [
        "http://www.facebook.com/jane.doe",
        "https://evil.com/jane.doe",
        "https://www.facebook.com.evil.com/jane.doe",
        "https://evilfacebook.com/jane.doe",
        "https://user:pw@www.facebook.com/jane.doe",
        "https://www.facebook.com:8443/jane.doe",
        "javascript:alert(1)",
        "//www.facebook.com/jane.doe",
        "",
        "https://www.facebook.com/",
        "https://www.facebook.com/profile.php",
        "https://www.facebook.com/profile.php?id=abc",
        "https://www.facebook.com/profile.php?id=1&id=2",
        "https://www.facebook.com/jane.doe/friends",
        "https://www.facebook.com/people/Jane/1000",
        "https://www.facebook.com/friends",
        "https://www.facebook.com/photo.php?fbid=1",
        "https://www.facebook.com/abc",
        "https://www.facebook.com/profile.php?id=\u0661\u0662\u0663",
    ],
)
def test_rejected_urls(url: str) -> None:
    with pytest.raises(InvalidProfileUrl):
        canonicalize_profile_url(url)


def test_validate_allows_non_profile_facebook_paths() -> None:
    validate_facebook_url("https://www.facebook.com/jane.doe/friends")


def test_account_identity_keys_roundtrip() -> None:
    by_id = AccountIdentity.from_profile_url("https://www.facebook.com/profile.php?id=42000")
    by_name = AccountIdentity.from_profile_url("https://www.facebook.com/me.name")
    assert by_id.key == "id:42000"
    assert by_name.key == "url:https://www.facebook.com/me.name"
    assert AccountIdentity.from_key(by_id.key) == by_id
    assert AccountIdentity.from_key(by_name.key) == by_name


def test_bad_account_key() -> None:
    with pytest.raises(InvalidProfileUrl):
        AccountIdentity.from_key("nonsense")


def test_same_account_rules() -> None:
    id_a = AccountIdentity.from_key("id:11111")
    id_b = AccountIdentity.from_key("id:22222")
    name_a = AccountIdentity.from_key("url:https://www.facebook.com/aaaaa")
    name_b = AccountIdentity.from_key("url:https://www.facebook.com/bbbbb")
    assert same_account(id_a, AccountIdentity.from_key("id:11111"))
    assert not same_account(id_a, id_b)
    assert same_account(name_a, AccountIdentity.from_key(name_a.key))
    assert not same_account(name_a, name_b)
    assert not same_account(id_a, name_a)


def test_friends_list_urls() -> None:
    assert friends_list_url(AccountIdentity.from_key("id:11111")).endswith("?id=11111&sk=friends")
    assert friends_list_url(AccountIdentity.from_key("url:https://www.facebook.com/aaaaa")) == (
        "https://www.facebook.com/aaaaa/friends"
    )
    validate_facebook_url(friends_list_url(AccountIdentity.from_key("id:11111")))


@pytest.mark.parametrize(
    ("text", "count"),
    [
        ("Friends\n1,234 friends", 1234),
        ("5000 Friends", 5000),
        ("1 friend", 1),
        ("12 mutual friends", None),
        ("nothing here", None),
    ],
)
def test_displayed_count(text: str, count: int | None) -> None:
    assert parse_displayed_count(text) == count


def test_session_url_checks() -> None:
    check_session_url("https://www.facebook.com/jane.doe/friends")
    with pytest.raises(AuthenticationLost):
        check_session_url("https://www.facebook.com/login/?next=x")
    with pytest.raises(SecurityChallenge):
        check_session_url("https://www.facebook.com/checkpoint/1501092823525282/")
    with pytest.raises(SecurityChallenge):
        check_session_url("https://www.facebook.com/two_step_verification/authentication/")


@pytest.mark.parametrize(
    ("href", "shape"),
    [
        ("https://www.facebook.com/people/Jane-Doe/100012345/", "fb/a/a-a/9/"),
        ("https://www.facebook.com/jane.doe/friends?lst=1%3A2&sk=x", "fb/a.a/a?lst&sk"),
        ("https://evil.com/x", "other-host/a"),
        ("https://www.facebook.com/profile.php?id=5&sk=friends", "fb/a.a?id&sk"),
    ],
)
def test_link_shape_masks_names_and_ids(href: str, shape: str) -> None:
    assert link_shape(href) == shape
