"""Manipulation des attributs Zimbra ("a": [{"n":..., "_content":...}])."""
import fnmatch

COMMON_STRIP = {"objectClass", "zimbraCreateTimestamp", "entryUUID", "structuralObjectClass",
                "creatorsName", "modifiersName", "createTimestamp", "modifyTimestamp", "entryCSN"}

ACCOUNT_STRIP = COMMON_STRIP | {
    "zimbraId", "zimbraMailHost", "zimbraMailTransport", "mail", "uid", "zimbraMailDeliveryAddress",
    "zimbraMailAlias", "userPassword", "zimbraLastLogonTimestamp", "zimbraAuthTokens",
    "zimbraAuthTokenValidityValue", "zimbraCsrfTokenData", "zimbraMailboxLocator",
    "zimbraPasswordLockoutFailureTime", "zimbraPasswordLockoutLockedTime", "zimbraLastPurgeTime",
    "zimbraGalLastSuccessfulSyncTimestamp", "zimbraGalLastFailedSyncTimestamp", "thumbnailPhoto",
    "jpegPhoto", "zimbraCOSId", "zimbraMailHostPool", "zimbraDataSourceLastSync",
}
DL_STRIP = COMMON_STRIP | {"zimbraId", "mail", "uid", "zimbraMailAlias", "zimbraMailForwardingAddress",
                           "zimbraMailHost", "zimbraMailDeliveryAddress", "cn"}
DOMAIN_STRIP = COMMON_STRIP | {"zimbraId", "zimbraDomainName", "dc", "o", "zimbraDomainDefaultCOSId",
                               "zimbraDomainAliasTargetId", "zimbraGalAccountId",
                               "zimbraDomainAggregateQuotaLastUsage", "zimbraDomainCOSMaxAccounts",
                               "zimbraDomainDefaultExternalUserCOSId"}
COS_STRIP = COMMON_STRIP | {"zimbraId", "cn", "zimbraMailHostPool"}


def attrs_of(obj: dict) -> dict[str, list[str]]:
    out: dict[str, list[str]] = {}
    a = obj.get("a") or []
    if isinstance(a, dict):
        a = [a]
    for item in a:
        out.setdefault(item["n"], []).append(str(item.get("_content", "")))
    return out


def to_a(d: dict) -> list[dict]:
    out = []
    for k, vals in d.items():
        for v in (vals if isinstance(vals, list) else [vals]):
            if v is None or v == "":
                continue
            out.append({"n": k, "_content": v})
    return out


def first(d: dict, k: str, default=None):
    v = d.get(k)
    return v[0] if v else default


def strip(d: dict, names: set[str]) -> dict:
    return {k: v for k, v in d.items() if k not in names}


def without_volatile(d: dict, patterns: list[str]) -> dict:
    return {k: v for k, v in d.items() if not any(fnmatch.fnmatchcase(k, p) for p in patterns)}


def diff_attrs(old: dict, new: dict) -> dict:
    out = {}
    for k in sorted(set(old) | set(new)):
        if sorted(old.get(k, [])) != sorted(new.get(k, [])):
            out[k] = {"old": "; ".join(old.get(k, []))[:200], "new": "; ".join(new.get(k, []))[:200]}
    return out
