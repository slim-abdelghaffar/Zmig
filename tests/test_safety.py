"""Le site source ne doit recevoir que des opérations de lecture."""
import pytest

from app import settings
from app.safety import (ReadOnlyViolation, check_source_rest, check_source_soap, validate_extra_args,
                        validate_imapsync_cmd)
from app.zimbra.soap import SourceSoap


@pytest.mark.parametrize("name", [
    "CreateAccountRequest", "ModifyAccountRequest", "DeleteAccountRequest", "CreateDomainRequest",
    "ModifyCosRequest", "SetPasswordRequest", "FlushCacheRequest", "AddAccountAliasRequest",
    "DelegateAuthRequest", "ModifyConfigRequest", "PurgeMessagesRequest", "RenameAccountRequest",
    "GetAccountRequestX", "AddDistributionListMemberRequest", "ReIndexRequest",
])
def test_source_soap_write_blocked(name):
    with pytest.raises(ReadOnlyViolation):
        check_source_soap(name, "urn:zimbraAdmin")


def test_source_soap_reads_allowed():
    for n in ("GetAllDomainsRequest", "SearchDirectoryRequest", "GetQuotaUsageRequest", "GetServiceStatusRequest"):
        check_source_soap(n, "urn:zimbraAdmin")
    check_source_soap("GetFolderRequest", "urn:zimbraMail")


def test_mail_namespace_writes_blocked():
    for n in ("SendMsgRequest", "ItemActionRequest", "MsgActionRequest", "FolderActionRequest",
              "CreateContactRequest", "ImportContactsRequest"):
        with pytest.raises(ReadOnlyViolation):
            check_source_soap(n, "urn:zimbraMail")
    with pytest.raises(ReadOnlyViolation):  # bon nom, mauvais namespace
        check_source_soap("GetFolderRequest", "urn:zimbraAdmin")


def test_source_client_blocks_before_network():
    # hôte injoignable : si la garde ne bloquait pas avant le réseau, on aurait une erreur de connexion
    cli = SourceSoap("192.0.2.1", 7071, "admin@x", "pw")
    with pytest.raises(ReadOnlyViolation):
        cli.call("CreateAccountRequest", {"name": "a@b"})
    with pytest.raises(ReadOnlyViolation):
        cli.call("DeleteDomainRequest", {"id": "x"})


def test_source_rest():
    check_source_rest("GET", "/home/user@dom.tld/", {"fmt": "tgz", "types": "contact"})
    for method, path, params in [
        ("POST", "/home/user@dom.tld/", {"fmt": "tgz"}),
        ("GET", "/home/user@dom.tld/", {"fmt": "tgz", "resolve": "replace"}),
        ("GET", "/service/admin/soap", {"fmt": "tgz"}),
        ("GET", "/home/user@dom.tld/Inbox", {"fmt": "tgz"}),
        ("DELETE", "/home/user@dom.tld/", {"fmt": "tgz"}),
    ]:
        with pytest.raises(ReadOnlyViolation):
            check_source_rest(method, path, params)


@pytest.mark.parametrize("args", [
    ["--delete1"], ["--expunge1"], ["--delete1emptyfolders"], ["--host1", "1.2.3.4"],
    ["--ssl1"], ["--password1", "x"], ["--proxyauth1"], ["--regextrans1", "x"], ["--port1=993"],
])
def test_imapsync_extra_args_blocked(args):
    with pytest.raises(ReadOnlyViolation):
        validate_extra_args(args)


def test_imapsync_extra_args_ok():
    validate_extra_args(["--delete2duplicates", "--maxage", "30", "--exclude", "Junk"])


def test_imapsync_cmd_must_use_proxy():
    base = ["imapsync", "--host1", "127.0.0.1", "--port1", "1234", "--nossl1", "--notls1", "--user1", "u"]
    validate_imapsync_cmd(base, 1234)
    with pytest.raises(ReadOnlyViolation):
        validate_imapsync_cmd(["imapsync", "--host1", "10.0.0.1", "--port1", "993", "--nossl1", "--notls1"], 1234)
    with pytest.raises(ReadOnlyViolation):
        validate_imapsync_cmd(base + ["--delete1"], 1234)
    with pytest.raises(ReadOnlyViolation):
        validate_imapsync_cmd(["imapsync", "--host1", "127.0.0.1", "--port1", "1234"], 1234)


def test_built_imapsync_cmd(monkeypatch):
    from app import imapsync
    settings.save({"source": {"host": "10.0.0.1", "admin_user": "admin@a", "admin_password": "p"},
                   "target": {"host": "10.0.0.2", "admin_user": "admin@a", "admin_password": "p"}})
    cmd = imapsync.build_cmd("u@a", "delta", "/tmp/p1", "/tmp/p2", 4242)
    assert cmd[cmd.index("--host1") + 1] == "127.0.0.1"
    assert "10.0.0.1" not in cmd  # la source n'est jamais adressée directement par imapsync
    assert "--delete1" not in cmd and "--expunge1" not in cmd
    assert "--usecache" in cmd
    settings.save({"tuning": {"imapsync_extra_args": "--delete1"}})
    with pytest.raises(ReadOnlyViolation):
        imapsync.build_cmd("u@a", "delta", "/tmp/p1", "/tmp/p2", 4242)
    settings.save({"tuning": {"imapsync_extra_args": ""}})


def test_source_ldap_is_read_only(monkeypatch):
    from app import ldapops
    settings.save({"source": {"host": "192.0.2.1", "ldap_password": "x"}})
    sl = ldapops.SourceLdap()
    assert sl._conn.read_only is True
    assert not hasattr(sl, "set_password_hash") and not hasattr(sl, "add_child")


def test_forbidden_host_blocked_everywhere(monkeypatch):
    """10.10.10.10 (production réelle) : refusé sur tous les canaux, AVANT toute connexion."""
    from app import ldapops
    from app.imapproxy import ReadOnlyImapProxy
    from app.phases import services
    from app.safety import check_host
    from app.zimbra.soap import TargetSoap
    for h in ("10.10.10.10", "ldap://10.10.10.10:389", "https://10.10.10.10:7071/x"):
        with pytest.raises(ReadOnlyViolation):
            check_host(h)
    check_host("10.10.7.33")  # la source autorisée passe
    with pytest.raises(ReadOnlyViolation):
        SourceSoap("10.10.10.10", 7071, "admin@x", "pw")
    with pytest.raises(ReadOnlyViolation):
        TargetSoap("10.10.10.10", 7071, "admin@x", "pw")
    settings.save({"source": {"ldap_url": "ldap://10.10.10.10:389", "ldap_password": "x"}})
    with pytest.raises(ReadOnlyViolation):
        ldapops.SourceLdap()
    settings.save({"source": {"ldap_url": "", "host": "10.10.10.10"}})
    assert "Hôte interdit" in services.check_side("source")["error"]
    proxy = ReadOnlyImapProxy(upstream=("10.10.10.10", 993, "ssl", False))
    import asyncio
    with pytest.raises(ReadOnlyViolation):
        asyncio.run(proxy._upstream())
    settings.save({"source": {"host": "", "ldap_url": ""}})
