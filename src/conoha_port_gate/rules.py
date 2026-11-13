"""Security group ingress rule generation."""

from __future__ import annotations

from dataclasses import dataclass

from .config import Config, Profile


@dataclass(frozen=True)
class IngressRule:
    protocol: str
    port: int
    cidr: str
    purpose: str


def build_ingress_rules(cfg: Config, profile: Profile, home_ip: str) -> list[IngressRule]:
    """Build the minimal set of ingress rules for one session.

    Every service contributes one rule per allowed CIDR. The rathole control
    port and optional debug SSH are added separately. Duplicates are removed.
    """
    if not home_ip:
        raise ValueError("home IP is required to build ingress rules")

    rules: list[IngressRule] = []

    for service in profile.services:
        cidrs = (
            [f"{home_ip}/32"]
            if service.allow_from_client_ip
            else list(service.allow)
        )
        for cidr in cidrs:
            rules.append(
                IngressRule(service.protocol, service.port, cidr, service.name)
            )

    relay_cidr = "0.0.0.0/0" if cfg.defaults.relay_public else f"{home_ip}/32"
    rules.append(
        IngressRule("tcp", cfg.rathole.control_port, relay_cidr, "rathole-control")
    )

    if profile.debug_ssh and profile.ssh_port:
        rules.append(
            IngressRule("tcp", profile.ssh_port, f"{home_ip}/32", "debug-ssh")
        )

    seen: set[tuple[str, int, str]] = set()
    unique: list[IngressRule] = []
    for rule in rules:
        key = (rule.protocol, rule.port, rule.cidr)
        if key not in seen:
            seen.add(key)
            unique.append(rule)

    if len(unique) > 100:
        raise ValueError("too many security group rules (max 100)")
    return unique


def assert_no_all_protocol(rules: list[IngressRule]) -> None:
    """Defensive check: never create an ingress rule without a protocol."""
    for rule in rules:
        if rule.protocol not in ("tcp", "udp", "icmp"):
            raise ValueError(f"invalid protocol in ingress rule: {rule.protocol}")
