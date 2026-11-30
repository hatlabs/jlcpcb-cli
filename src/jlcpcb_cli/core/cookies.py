"""Browser cookie records and which hosts they belong to (RFC 6265, 5.1.3)."""

from dataclasses import dataclass

JLCPCB_HOST = "jlcpcb.com"


def domain_matches(host: str, domain: str) -> bool:
    """True if ``host`` is ``domain`` or a subdomain of it."""
    return host == domain or host.endswith(f".{domain}")


@dataclass(frozen=True)
class Cookie:
    name: str
    value: str
    domain: str
    host_only: bool

    @classmethod
    def from_saved(cls, saved: dict) -> "Cookie":
        """Build from a browser cookie record.

        Browsers mark a cookie that also covers subdomains with a leading dot
        on its domain. A record without a domain belongs to no host.
        """
        domain = saved.get("domain", "")
        return cls(
            name=saved["name"],
            value=saved["value"],
            domain=domain.removeprefix("."),
            host_only=not domain.startswith("."),
        )

    def is_sent_to(self, host: str) -> bool:
        if self.host_only:
            return host == self.domain
        return domain_matches(host, self.domain)


def is_jlcpcb_cookie(saved: dict) -> bool:
    """True if a browser cookie record belongs to jlcpcb.com or a subdomain."""
    return domain_matches(Cookie.from_saved(saved).domain, JLCPCB_HOST)
