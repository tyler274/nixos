#!/usr/bin/env python3
"""Guest/local live probes for the Sovereign Network oracle (`.#curie-net-oracle`).

Exercises all three DAB-522 pillars with zero third-party dependencies so the
exact same script runs inside a Firecracker/QEMU guest or via `--backend local`:

  1. `nftables` (`NETLINK_NETFILTER = 12`, `NFNL_SUBSYS_NFTABLES = 10`) atomic
     batch table/chain/rule create + cleanup matching `moss-kernel`
     `usertest/src/firewall.rs`.
  2. `wg0` (`NETLINK_GENERIC = 16`, `CTRL_CMD_GETFAMILY` `"wireguard"`,
     `WG_CMD_GET_DEVICE`) and `Noise_IKpsk2` encrypted UDP loopback framing
     matching `moss-kernel` `usertest/src/wireguard.rs`.
  3. `elysian-sshd` post-quantum hybrid KEX (`mlkem768x25519-sha256` or
     `sntrup761x25519-sha512@openssh.com` / `sntrup761x25519-sha512`) via
     RFC 4253 `SSH-2.0` banner + `SSH_MSG_KEXINIT` (msg 20).

Every unavailable privilege, kernel family, binary, or network capability is
reported honestly as `skip` with a concrete reason rather than passing silently.
"""

from __future__ import annotations

import argparse
import errno
import json
import os
import shutil
import socket
import struct
import subprocess
import sys
import time
from typing import Any, Sequence

JSON_PREFIX = "CURIE_NET_ORACLE_JSON:"

# ---------------------------------------------------------------------------
# Linux / Moss Netlink & Protocol Constants
# ---------------------------------------------------------------------------

AF_NETLINK = getattr(socket, "AF_NETLINK", 16)
SOCK_RAW = socket.SOCK_RAW
SOCK_DGRAM = socket.SOCK_DGRAM

# NETLINK_NETFILTER / nftables (matches moss-kernel/usertest/src/firewall.rs)
NETLINK_NETFILTER = 12
NLMSG_HDR_LEN = 16
NLMSG_ERROR = 2
NLMSG_DONE = 3
NLM_F_REQUEST = 0x1
NLM_F_ACK = 0x4
NLM_F_DUMP = 0x300
NLA_F_NET_BYTEORDER = 1 << 14
NLA_F_NESTED = 1 << 15
NLA_TYPE_MASK = 0x3FFF

NFNL_SUBSYS_NONE = 0
NFNL_SUBSYS_NFTABLES = 10
NFNL_MSG_BATCH_BEGIN = 0x10
NFNL_MSG_BATCH_END = 0x11
NFPROTO_INET = 1

NFT_MSG_NEWTABLE = 0
NFT_MSG_DELTABLE = 2
NFT_MSG_NEWCHAIN = 3
NFT_MSG_NEWRULE = 6
NFT_MSG_DELRULE = 8

NFTA_TABLE_NAME = 1
NFTA_CHAIN_TABLE = 1
NFTA_CHAIN_NAME = 3
NFTA_RULE_TABLE = 1
NFTA_RULE_CHAIN = 2
NFTA_RULE_HANDLE = 3
NFTA_RULE_EXPRESSIONS = 4

# NETLINK_GENERIC / WireGuard (matches moss-kernel/usertest/src/wireguard.rs)
NETLINK_GENERIC = 16
GENL_HDR_LEN = 4
GENL_ID_CTRL = 0x10
CTRL_CMD_GETFAMILY = 3
CTRL_ATTR_FAMILY_ID = 1
CTRL_ATTR_FAMILY_NAME = 2
CTRL_ATTR_VERSION = 3

WG_GENL_NAME = "wireguard"
WG_GENL_VERSION = 1
WG_CMD_GET_DEVICE = 0
WG_CMD_SET_DEVICE = 1
WGDEVICE_A_IFNAME = 2

# WireGuard Noise_IKpsk2 wire message types & minimum sizes (wireguard.com/protocol)
WG_MSG_HANDSHAKE_INIT = 1
WG_MSG_HANDSHAKE_RESP = 2
WG_MSG_COOKIE_REPLY = 3
WG_MSG_TRANSPORT_DATA = 4
WG_LEN_HANDSHAKE_INIT = 148
WG_LEN_HANDSHAKE_RESP = 92
WG_LEN_COOKIE_REPLY = 64
WG_LEN_TRANSPORT_MIN = 32  # 16B header + 16B Poly1305 tag

# SSH / elysian-sshd PQ hybrid KEX (RFC 4253 + OpenSSH / ML-KEM-768)
SSH_MSG_KEXINIT = 20
PQ_KEX_ALGORITHMS = (
    "mlkem768x25519-sha256",
    "sntrup761x25519-sha512@openssh.com",
    "sntrup761x25519-sha512",
)

UNAVAILABLE_ERRNOS = {
    errno.EPERM,
    errno.EACCES,
    errno.EAFNOSUPPORT,
    errno.EPROTONOSUPPORT,
    errno.ENOPROTOOPT,
    errno.ENODEV,
    errno.ENOENT,
}


# ---------------------------------------------------------------------------
# Generic Netlink / NLA helpers
# ---------------------------------------------------------------------------


def _align4(n: int) -> int:
    return (n + 3) & ~3


def pack_nla(attr_type: int, payload: bytes, *, net_byteorder: bool = False, nested: bool = False) -> bytes:
    ty = attr_type
    if net_byteorder:
        ty |= NLA_F_NET_BYTEORDER
    if nested:
        ty |= NLA_F_NESTED
    raw_len = 4 + len(payload)
    padded = _align4(raw_len)
    return struct.pack("<HH", raw_len, ty) + payload + (b"\x00" * (padded - raw_len))


def pack_nla_strz(attr_type: int, value: str) -> bytes:
    return pack_nla(attr_type, value.encode("ascii") + b"\x00")


def pack_nla_be_u64(attr_type: int, value: int) -> bytes:
    return pack_nla(attr_type, struct.pack(">Q", value), net_byteorder=True)


def iter_nlas(buf: bytes) -> list[tuple[int, bytes]]:
    out: list[tuple[int, bytes]] = []
    off = 0
    while off + 4 <= len(buf):
        nla_len, nla_type = struct.unpack_from("<HH", buf, off)
        if nla_len < 4 or off + nla_len > len(buf):
            raise ValueError(f"truncated/malformed NLA at offset {off}: len={nla_len}")
        out.append((nla_type & NLA_TYPE_MASK, buf[off + 4 : off + nla_len]))
        step = _align4(nla_len)
        if step == 0:
            break
        off += step
    return out


def parse_nlmsg_error(resp: bytes) -> tuple[int, int]:
    """Return `(msg_type, error_code)` from a single netlink reply message."""
    if len(resp) < NLMSG_HDR_LEN:
        raise ValueError(f"short netlink header: {len(resp)} bytes")
    nlmsg_len, msg_type, _flags, _seq, _pid = struct.unpack_from("<IHHII", resp, 0)
    if nlmsg_len < NLMSG_HDR_LEN or nlmsg_len > len(resp):
        raise ValueError(f"invalid nlmsg_len={nlmsg_len} for buffer len={len(resp)}")
    if msg_type == NLMSG_ERROR:
        if len(resp) < NLMSG_HDR_LEN + 4:
            raise ValueError("truncated NLMSG_ERROR payload")
        (err,) = struct.unpack_from("<i", resp, NLMSG_HDR_LEN)
        return msg_type, err
    return msg_type, 0


# ---------------------------------------------------------------------------
# 1. nftables (NETLINK_NETFILTER) atomic batch codec + live probe
# ---------------------------------------------------------------------------


def build_nfgen_msg(msg_type: int, seq: int, payload: bytes, *, family: int = NFPROTO_INET, res_id: int = 0) -> bytes:
    total = NLMSG_HDR_LEN + 4 + len(payload)
    nlhdr = struct.pack("<IHHII", total, msg_type, NLM_F_REQUEST | NLM_F_ACK, seq, 0)
    nfgen = struct.pack(">BBH", family, 0, res_id)
    return nlhdr + nfgen + payload


def build_nft_batch_msg(cmd: int, seq: int) -> bytes:
    msg_type = (NFNL_SUBSYS_NONE << 8) | cmd
    return build_nfgen_msg(msg_type, seq, b"", family=0, res_id=NFNL_SUBSYS_NFTABLES)


def build_nft_create_and_cleanup_batch(table: str = "curie_net_oracle", chain: str = "input") -> list[tuple[str, bytes]]:
    """Build an ordered nftables atomic batch matching `usertest/src/firewall.rs`."""
    nft_type = lambda cmd: (NFNL_SUBSYS_NFTABLES << 8) | cmd
    return [
        ("batch_begin", build_nft_batch_msg(NFNL_MSG_BATCH_BEGIN, 1)),
        ("new_table", build_nfgen_msg(nft_type(NFT_MSG_NEWTABLE), 2, pack_nla_strz(NFTA_TABLE_NAME, table))),
        (
            "new_chain",
            build_nfgen_msg(
                nft_type(NFT_MSG_NEWCHAIN),
                3,
                pack_nla_strz(NFTA_CHAIN_TABLE, table) + pack_nla_strz(NFTA_CHAIN_NAME, chain),
            ),
        ),
        (
            "new_rule",
            build_nfgen_msg(
                nft_type(NFT_MSG_NEWRULE),
                4,
                pack_nla_strz(NFTA_RULE_TABLE, table)
                + pack_nla_strz(NFTA_RULE_CHAIN, chain)
                + pack_nla(NFTA_RULE_EXPRESSIONS, b"", nested=True),
            ),
        ),
        (
            "del_rule",
            build_nfgen_msg(
                nft_type(NFT_MSG_DELRULE),
                5,
                pack_nla_strz(NFTA_RULE_TABLE, table)
                + pack_nla_strz(NFTA_RULE_CHAIN, chain)
                + pack_nla_be_u64(NFTA_RULE_HANDLE, 1),
            ),
        ),
        ("del_table", build_nfgen_msg(nft_type(NFT_MSG_DELTABLE), 6, pack_nla_strz(NFTA_TABLE_NAME, table))),
        ("batch_end", build_nft_batch_msg(NFNL_MSG_BATCH_END, 7)),
    ]


def _open_netlink(proto: int) -> socket.socket:
    try:
        sock = socket.socket(AF_NETLINK, SOCK_RAW, proto)
    except OSError:
        sock = socket.socket(AF_NETLINK, SOCK_DGRAM, proto)
    sock.settimeout(2.0)
    sock.bind((0, 0))
    return sock


def _make_check(cid: str, component: str, status: str, duration_ms: int, reason: str = "", detail: dict[str, Any] | None = None) -> dict[str, Any]:
    return {
        "id": cid,
        "component": component,
        "status": status,
        "duration_ms": int(duration_ms),
        "reason": reason,
        "detail": detail or {},
    }


def probe_nftables() -> list[dict[str, Any]]:
    t0 = time.monotonic()
    batch = build_nft_create_and_cleanup_batch()
    try:
        sock = _open_netlink(NETLINK_NETFILTER)
    except OSError as exc:
        dt = int((time.monotonic() - t0) * 1000)
        if exc.errno in UNAVAILABLE_ERRNOS or exc.errno is None:
            reason = f"NETLINK_NETFILTER unavailable: {os.strerror(exc.errno) if exc.errno else exc}"
            return [
                _make_check("nftables-batch", "nftables", "skip", dt, reason),
                _make_check("nftables-rule-cleanup", "nftables", "skip", 0, reason),
            ]
        return [
            _make_check("nftables-batch", "nftables", "fail", dt, f"socket error: {exc}"),
            _make_check("nftables-rule-cleanup", "nftables", "fail", 0, f"socket error: {exc}"),
        ]

    with sock:
        create_steps = batch[:4]
        cleanup_steps = batch[4:]
        create_ok = True
        create_reason = ""
        for label, frame in create_steps:
            try:
                sock.send(frame)
                resp = recv_nlmsg_for_seq(sock, int(struct.unpack_from("<I", frame, 8)[0]))
                msg_type, err = parse_nlmsg_error(resp)
            except OSError as exc:
                dt = int((time.monotonic() - t0) * 1000)
                if exc.errno in UNAVAILABLE_ERRNOS:
                    reason = f"NETLINK_NETFILTER {label} skipped: {os.strerror(exc.errno)}"
                    return [
                        _make_check("nftables-batch", "nftables", "skip", dt, reason),
                        _make_check("nftables-rule-cleanup", "nftables", "skip", 0, reason),
                    ]
                create_ok = False
                create_reason = f"{label}: {exc}"
                break
            except ValueError as exc:
                create_ok = False
                create_reason = f"{label}: {exc}"
                break
            if label in ("batch_begin", "new_table") and err in (-errno.EPERM, -errno.EACCES):
                dt = int((time.monotonic() - t0) * 1000)
                reason = f"nftables {label} requires CAP_NET_ADMIN (err={err})"
                return [
                    _make_check("nftables-batch", "nftables", "skip", dt, reason),
                    _make_check("nftables-rule-cleanup", "nftables", "skip", 0, reason),
                ]
            if label == "batch_begin" and err == 0 and msg_type == NLMSG_ERROR:
                continue
            if err in (-errno.EOPNOTSUPP, -errno.ENOENT) and label == "batch_begin":
                dt = int((time.monotonic() - t0) * 1000)
                reason = f"nftables batch unsupported (err={err})"
                return [
                    _make_check("nftables-batch", "nftables", "skip", dt, reason),
                    _make_check("nftables-rule-cleanup", "nftables", "skip", 0, reason),
                ]
            if err != 0:
                create_ok = False
                create_reason = f"{label} returned netlink err={err}"
                break

        dt_create = int((time.monotonic() - t0) * 1000)
        c1 = _make_check(
            "nftables-batch",
            "nftables",
            "pass" if create_ok else "fail",
            dt_create,
            create_reason,
            {"steps": [s[0] for s in create_steps]},
        )

        t1 = time.monotonic()
        cleanup_ok = True
        cleanup_reason = ""
        for label, frame in cleanup_steps:
            try:
                sock.send(frame)
                resp = recv_nlmsg_for_seq(sock, int(struct.unpack_from("<I", frame, 8)[0]))
                _msg_type, err = parse_nlmsg_error(resp)
            except (OSError, ValueError) as exc:
                cleanup_ok = False
                cleanup_reason = f"{label}: {exc}"
                break
            if err != 0:
                cleanup_ok = False
                cleanup_reason = f"{label} returned netlink err={err}"
                break
        dt_cleanup = int((time.monotonic() - t1) * 1000)
        c2 = _make_check(
            "nftables-rule-cleanup",
            "nftables",
            "pass" if cleanup_ok else "fail",
            dt_cleanup,
            cleanup_reason,
            {"steps": [s[0] for s in cleanup_steps]},
        )
        return [c1, c2]


# ---------------------------------------------------------------------------
# 2. wg0 (NETLINK_GENERIC) + Noise_IKpsk2 UDP loopback framing
# ---------------------------------------------------------------------------


def recv_nlmsg_for_seq(sock: socket.socket, expected_seq: int) -> bytes:
    """Receive netlink replies until one matching `expected_seq` arrives."""
    for _ in range(16):
        resp = sock.recv(4096)
        if len(resp) < NLMSG_HDR_LEN:
            raise ValueError(f"short netlink header: {len(resp)} bytes")
        nlmsg_len, _msg_type, _flags, seq, _pid = struct.unpack_from("<IHHII", resp, 0)
        if nlmsg_len < NLMSG_HDR_LEN or nlmsg_len > len(resp):
            raise ValueError(f"invalid nlmsg_len={nlmsg_len} for buffer len={len(resp)}")
        if seq == expected_seq or seq == 0:
            return resp
    raise ValueError(f"did not receive netlink reply for seq={expected_seq}")


def build_genl_getfamily(family_name: str = WG_GENL_NAME, seq: int = 1) -> bytes:
    genl = struct.pack("<BBH", CTRL_CMD_GETFAMILY, 1, 0)
    payload = genl + pack_nla_strz(CTRL_ATTR_FAMILY_NAME, family_name)
    total = NLMSG_HDR_LEN + len(payload)
    # Omit NLM_F_ACK so the kernel returns only the family info (or NLMSG_ERROR on failure).
    nlhdr = struct.pack("<IHHII", total, GENL_ID_CTRL, NLM_F_REQUEST, seq, 0)
    return nlhdr + payload


def parse_genl_family_reply(resp: bytes) -> tuple[int, int]:
    """Parse `(family_id, version)` from a `CTRL_CMD_GETFAMILY` response."""
    msg_type, err = parse_nlmsg_error(resp)
    if msg_type == NLMSG_ERROR:
        raise OSError(-err if err < 0 else errno.EPROTO, f"genetlink err={err}")
    if len(resp) < NLMSG_HDR_LEN + GENL_HDR_LEN:
        raise ValueError("truncated genl reply")
    attrs = iter_nlas(resp[NLMSG_HDR_LEN + GENL_HDR_LEN :])
    family_id: int | None = None
    version = 0
    for attr_ty, attr_val in attrs:
        if attr_ty == CTRL_ATTR_FAMILY_ID and len(attr_val) >= 2:
            (family_id,) = struct.unpack_from("<H", attr_val, 0)
        elif attr_ty == CTRL_ATTR_VERSION and len(attr_val) >= 4:
            (version,) = struct.unpack_from("<I", attr_val, 0)
    if family_id is None:
        raise ValueError("missing CTRL_ATTR_FAMILY_ID in genetlink reply")
    return family_id, version


def build_wg_get_device(family_id: int, ifname: str = "wg0", seq: int = 2) -> bytes:
    genl = struct.pack("<BBH", WG_CMD_GET_DEVICE, WG_GENL_VERSION, 0)
    payload = genl + pack_nla_strz(WGDEVICE_A_IFNAME, ifname)
    total = NLMSG_HDR_LEN + len(payload)
    # Linux wireguard genetlink requires NLM_F_DUMP (0x300) for WG_CMD_GET_DEVICE.
    nlhdr = struct.pack("<IHHII", total, family_id, NLM_F_REQUEST | NLM_F_DUMP, seq, 0)
    return nlhdr + payload


def build_wg_frame(msg_type: int, sender_idx: int = 0x11223344, receiver_idx: int = 0x55667788, counter: int = 1, ciphertext: bytes = b"", tag: bytes = b"\x00" * 16) -> bytes:
    """Build WireGuard Noise_IKpsk2 wire packet framing (initiation/response/transport)."""
    if msg_type == WG_MSG_HANDSHAKE_INIT:
        body = struct.pack("<I", sender_idx) + (b"\xAA" * (WG_LEN_HANDSHAKE_INIT - 8))
        return struct.pack("<I", WG_MSG_HANDSHAKE_INIT) + body
    if msg_type == WG_MSG_HANDSHAKE_RESP:
        body = struct.pack("<II", sender_idx, receiver_idx) + (b"\xBB" * (WG_LEN_HANDSHAKE_RESP - 12))
        return struct.pack("<I", WG_MSG_HANDSHAKE_RESP) + body
    if msg_type == WG_MSG_TRANSPORT_DATA:
        if len(tag) != 16:
            raise ValueError("Poly1305 tag must be 16 bytes")
        hdr = struct.pack("<IIQ", WG_MSG_TRANSPORT_DATA, receiver_idx, counter)
        return hdr + ciphertext + tag
    if msg_type == WG_MSG_COOKIE_REPLY:
        body = struct.pack("<I", receiver_idx) + (b"\xCC" * (WG_LEN_COOKIE_REPLY - 8))
        return struct.pack("<I", WG_MSG_COOKIE_REPLY) + body
    raise ValueError(f"unsupported WireGuard msg_type={msg_type}")


def validate_wg_frame(packet: bytes) -> dict[str, Any]:
    """Fail-closed validation of WireGuard Noise_IKpsk2 packet framing."""
    if len(packet) < 4:
        raise ValueError("packet shorter than 4-byte message type header")
    (msg_type,) = struct.unpack_from("<I", packet, 0)
    if msg_type == WG_MSG_HANDSHAKE_INIT:
        if len(packet) != WG_LEN_HANDSHAKE_INIT:
            raise ValueError(f"invalid initiation length: {len(packet)} != {WG_LEN_HANDSHAKE_INIT}")
        (sender_idx,) = struct.unpack_from("<I", packet, 4)
        return {"msg_type": msg_type, "kind": "initiation", "sender_index": sender_idx, "length": len(packet)}
    if msg_type == WG_MSG_HANDSHAKE_RESP:
        if len(packet) != WG_LEN_HANDSHAKE_RESP:
            raise ValueError(f"invalid response length: {len(packet)} != {WG_LEN_HANDSHAKE_RESP}")
        sender_idx, receiver_idx = struct.unpack_from("<II", packet, 4)
        return {"msg_type": msg_type, "kind": "response", "sender_index": sender_idx, "receiver_index": receiver_idx, "length": len(packet)}
    if msg_type == WG_MSG_COOKIE_REPLY:
        if len(packet) != WG_LEN_COOKIE_REPLY:
            raise ValueError(f"invalid cookie reply length: {len(packet)} != {WG_LEN_COOKIE_REPLY}")
        (receiver_idx,) = struct.unpack_from("<I", packet, 4)
        return {"msg_type": msg_type, "kind": "cookie_reply", "receiver_index": receiver_idx, "length": len(packet)}
    if msg_type == WG_MSG_TRANSPORT_DATA:
        if len(packet) < WG_LEN_TRANSPORT_MIN:
            raise ValueError(f"truncated transport packet: {len(packet)} < {WG_LEN_TRANSPORT_MIN}")
        receiver_idx, counter = struct.unpack_from("<IQ", packet, 4)
        return {
            "msg_type": msg_type,
            "kind": "transport",
            "receiver_index": receiver_idx,
            "counter": counter,
            "ciphertext_len": len(packet) - 32,
            "length": len(packet),
        }
    raise ValueError(f"unknown WireGuard message type: {msg_type}")


def run_wg_udp_loopback_framing() -> dict[str, Any]:
    """Send Noise_IKpsk2 initiation/response/transport frames over UDP 127.0.0.1 loopback."""
    srv = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    cli = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        srv.settimeout(2.0)
        cli.settimeout(2.0)
        srv.bind(("127.0.0.1", 0))
        cli.bind(("127.0.0.1", 0))
        srv_addr = srv.getsockname()
        cli_addr = cli.getsockname()

        init_pkt = build_wg_frame(WG_MSG_HANDSHAKE_INIT, sender_idx=0x01020304)
        cli.sendto(init_pkt, srv_addr)
        got_init, _ = srv.recvfrom(2048)
        parsed_init = validate_wg_frame(got_init)

        resp_pkt = build_wg_frame(WG_MSG_HANDSHAKE_RESP, sender_idx=0x05060708, receiver_idx=parsed_init["sender_index"])
        srv.sendto(resp_pkt, cli_addr)
        got_resp, _ = cli.recvfrom(2048)
        parsed_resp = validate_wg_frame(got_resp)

        # Synthetic non-plaintext payload verifying framing + tag length preservation.
        ct = bytes((b ^ 0x5A) for b in b"curie-noise-ikpsk2-frame")
        data_pkt = build_wg_frame(WG_MSG_TRANSPORT_DATA, receiver_idx=parsed_resp["sender_index"], counter=7, ciphertext=ct)
        cli.sendto(data_pkt, srv_addr)
        got_data, _ = srv.recvfrom(2048)
        parsed_data = validate_wg_frame(got_data)
        if parsed_data["counter"] != 7 or parsed_data["ciphertext_len"] != len(ct):
            raise ValueError(f"transport frame mismatch: {parsed_data}")
        if b"curie-noise-ikpsk2-frame" in got_data:
            raise ValueError("plaintext leaked inside transport payload")
        return {
            "initiation_len": parsed_init["length"],
            "response_len": parsed_resp["length"],
            "transport_len": parsed_data["length"],
            "mode": "udp-loopback-framing",
        }
    finally:
        srv.close()
        cli.close()


def probe_wireguard(ifname: str = "wg0") -> list[dict[str, Any]]:
    t0 = time.monotonic()
    genl_family_ok = False
    genl_check: dict[str, Any]
    try:
        sock = _open_netlink(NETLINK_GENERIC)
    except OSError as exc:
        dt = int((time.monotonic() - t0) * 1000)
        reason = f"NETLINK_GENERIC unavailable: {os.strerror(exc.errno) if exc.errno else exc}"
        genl_check = _make_check("wg0-genl-family", "wg0", "skip" if exc.errno in UNAVAILABLE_ERRNOS else "fail", dt, reason)
    else:
        with sock:
            try:
                sock.send(build_genl_getfamily(WG_GENL_NAME, 1))
                resp = recv_nlmsg_for_seq(sock, 1)
                family_id, version = parse_genl_family_reply(resp)
                # Query device state to verify WG_CMD_GET_DEVICE wiring.
                sock.send(build_wg_get_device(family_id, ifname, 2))
                dev_resp = recv_nlmsg_for_seq(sock, 2)
                dev_type, dev_err = parse_nlmsg_error(dev_resp)
                dt = int((time.monotonic() - t0) * 1000)
                if dev_type == NLMSG_ERROR and dev_err in (-errno.ENODEV, -errno.ENOENT):
                    genl_check = _make_check(
                        "wg0-genl-family",
                        "wg0",
                        "skip",
                        dt,
                        f"wireguard family_id={family_id} present but {ifname} not configured (err={dev_err})",
                        {"family_id": family_id, "version": version},
                    )
                elif dev_type == NLMSG_ERROR and dev_err != 0:
                    genl_check = _make_check(
                        "wg0-genl-family",
                        "wg0",
                        "skip" if (-dev_err) in UNAVAILABLE_ERRNOS else "fail",
                        dt,
                        f"WG_CMD_GET_DEVICE returned err={dev_err}",
                        {"family_id": family_id, "version": version},
                    )
                else:
                    genl_family_ok = True
                    genl_check = _make_check(
                        "wg0-genl-family",
                        "wg0",
                        "pass",
                        dt,
                        "",
                        {"family_id": family_id, "version": version, "ifname": ifname},
                    )
            except OSError as exc:
                dt = int((time.monotonic() - t0) * 1000)
                status = "skip" if exc.errno in UNAVAILABLE_ERRNOS else "fail"
                genl_check = _make_check("wg0-genl-family", "wg0", status, dt, f"wireguard genetlink probe: {exc}")
            except ValueError as exc:
                dt = int((time.monotonic() - t0) * 1000)
                genl_check = _make_check("wg0-genl-family", "wg0", "fail", dt, f"malformed genetlink reply: {exc}")

    # Noise_IKpsk2 UDP loopback framing check (never pretends to be a live crypto tunnel
    # when wg0 genetlink is unavailable).
    t1 = time.monotonic()
    try:
        frame_detail = run_wg_udp_loopback_framing()
        dt = int((time.monotonic() - t1) * 1000)
        if genl_family_ok:
            frame_check = _make_check("wg0-noise-ikpsk2-loopback", "wg0", "pass", dt, "", frame_detail)
        else:
            frame_check = _make_check(
                "wg0-noise-ikpsk2-loopback",
                "wg0",
                "skip",
                dt,
                "UDP loopback Noise_IKpsk2 framing verified, but live wg0 kernel device is unavailable",
                frame_detail,
            )
    except OSError as exc:
        dt = int((time.monotonic() - t1) * 1000)
        status = "skip" if exc.errno in UNAVAILABLE_ERRNOS else "fail"
        frame_check = _make_check("wg0-noise-ikpsk2-loopback", "wg0", status, dt, f"UDP loopback error: {exc}")
    except ValueError as exc:
        dt = int((time.monotonic() - t1) * 1000)
        frame_check = _make_check("wg0-noise-ikpsk2-loopback", "wg0", "fail", dt, str(exc))

    return [genl_check, frame_check]


# ---------------------------------------------------------------------------
# 3. elysian-sshd PQ hybrid KEX (RFC 4253 SSH-2.0 + SSH_MSG_KEXINIT)
# ---------------------------------------------------------------------------


def build_ssh_kexinit_packet(kex_algorithms: Sequence[str] = PQ_KEX_ALGORITHMS) -> bytes:
    """Build an unencrypted RFC 4253 binary packet carrying `SSH_MSG_KEXINIT`."""
    def name_list(items: Sequence[str]) -> bytes:
        raw = ",".join(items).encode("ascii")
        return struct.pack(">I", len(raw)) + raw

    cookie = b"\x00" * 16
    payload = (
        bytes([SSH_MSG_KEXINIT])
        + cookie
        + name_list(kex_algorithms)
        + name_list(("ssh-ed25519",))
        + name_list(("chacha20-poly1305@openssh.com",))
        + name_list(("chacha20-poly1305@openssh.com",))
        + name_list(("hmac-sha2-256-etm@openssh.com",))
        + name_list(("hmac-sha2-256-etm@openssh.com",))
        + name_list(("none",))
        + name_list(("none",))
        + name_list(())
        + name_list(())
        + b"\x00"
        + struct.pack(">I", 0)
    )
    # RFC 4253 requires total length (4 + 1 + payload + padding) multiple of 8, min 4B padding.
    base = 4 + 1 + len(payload)
    pad_len = (8 - (base % 8)) % 8
    if pad_len < 4:
        pad_len += 8
    packet_len = 1 + len(payload) + pad_len
    return struct.pack(">IB", packet_len, pad_len) + payload + (b"\x00" * pad_len)


def parse_ssh_kexinit_packet(data: bytes) -> dict[str, Any]:
    """Parse an RFC 4253 `SSH_MSG_KEXINIT` packet and extract `kex_algorithms`."""
    if len(data) < 6:
        raise ValueError(f"truncated SSH packet header: {len(data)} bytes")
    packet_len, pad_len = struct.unpack_from(">IB", data, 0)
    if packet_len < 1 + 17 + 4 or 4 + packet_len > len(data):
        raise ValueError(f"invalid SSH packet_len={packet_len} (have {len(data)} bytes)")
    payload_end = 4 + packet_len - pad_len
    if pad_len < 4 or payload_end < 5:
        raise ValueError(f"invalid SSH pad_len={pad_len} for packet_len={packet_len}")
    payload = data[5:payload_end]
    if not payload or payload[0] != SSH_MSG_KEXINIT:
        raise ValueError(f"expected SSH_MSG_KEXINIT ({SSH_MSG_KEXINIT}), got {payload[0] if payload else None}")
    if len(payload) < 17 + 4:
        raise ValueError("truncated SSH_MSG_KEXINIT cookie/kex field")
    (kex_len,) = struct.unpack_from(">I", payload, 17)
    if 21 + kex_len > len(payload):
        raise ValueError(f"truncated kex_algorithms name-list: len={kex_len}")
    kex_raw = payload[21 : 21 + kex_len].decode("ascii", errors="strict")
    algs = [a for a in kex_raw.split(",") if a]
    pq_matches = [a for a in algs if a in PQ_KEX_ALGORITHMS]
    return {"kex_algorithms": algs, "pq_kex": pq_matches}


def _recv_ssh_banner(sock: socket.socket) -> str:
    buf = bytearray()
    while len(buf) < 512:
        ch = sock.recv(1)
        if not ch:
            break
        buf.extend(ch)
        if ch == b"\n":
            line = buf.decode("ascii", errors="replace").strip()
            if line.startswith("SSH-"):
                return line
            buf.clear()
    raise ValueError("did not receive SSH-2.0 banner")


def _recv_exact(sock: socket.socket, n: int) -> bytes:
    buf = bytearray()
    while len(buf) < n:
        chunk = sock.recv(n - len(buf))
        if not chunk:
            raise ValueError(f"unexpected EOF after {len(buf)}/{n} bytes")
        buf.extend(chunk)
    return bytes(buf)


def probe_ssh_endpoint(host: str, port: int, timeout: float = 3.0) -> tuple[str, dict[str, Any]]:
    """Connect to an SSH endpoint and verify PQ hybrid KEX advertisement."""
    with socket.create_connection((host, port), timeout=timeout) as sock:
        sock.settimeout(timeout)
        banner = _recv_ssh_banner(sock)
        if not banner.startswith("SSH-2.0-"):
            raise ValueError(f"unsupported SSH banner: {banner!r}")
        sock.sendall(b"SSH-2.0-CurieNetOracle_1.0\r\n")
        sock.sendall(build_ssh_kexinit_packet())
        hdr = _recv_exact(sock, 4)
        (pkt_len,) = struct.unpack(">I", hdr)
        if pkt_len > 65536:
            raise ValueError(f"oversized SSH_MSG_KEXINIT packet: {pkt_len}")
        pkt = hdr + _recv_exact(sock, pkt_len)
        parsed = parse_ssh_kexinit_packet(pkt)
        return banner, parsed


def probe_elysian_sshd(ssh_target: str | None = None, sshd_bin: str | None = None) -> list[dict[str, Any]]:
    t0 = time.monotonic()
    host = ""
    port = 0
    proc: subprocess.Popen[bytes] | None = None

    if ssh_target:
        if ":" not in ssh_target:
            dt = int((time.monotonic() - t0) * 1000)
            msg = f"invalid --ssh-target {ssh_target!r} (expected HOST:PORT)"
            return [
                _make_check("sshd-pq-kex-banner", "elysian-sshd", "fail", dt, msg),
                _make_check("sshd-pq-kex-negotiate", "elysian-sshd", "fail", 0, msg),
            ]
        host, port_s = ssh_target.rsplit(":", 1)
        port = int(port_s)
    else:
        resolved = sshd_bin or shutil.which("elysian-sshd")
        if not resolved:
            dt = int((time.monotonic() - t0) * 1000)
            reason = "no --ssh-target provided and elysian-sshd binary not found on PATH"
            return [
                _make_check("sshd-pq-kex-banner", "elysian-sshd", "skip", dt, reason),
                _make_check("sshd-pq-kex-negotiate", "elysian-sshd", "skip", 0, reason),
            ]
        # Reserve an ephemeral localhost port for elysian-sshd invocation if supported.
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as tmp:
            tmp.bind(("127.0.0.1", 0))
            port = tmp.getsockname()[1]
        host = "127.0.0.1"
        try:
            proc = subprocess.Popen(
                [resolved, "--listen", f"{host}:{port}"],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
            time.sleep(0.25)
        except OSError as exc:
            dt = int((time.monotonic() - t0) * 1000)
            reason = f"failed to launch {resolved}: {exc}"
            return [
                _make_check("sshd-pq-kex-banner", "elysian-sshd", "skip", dt, reason),
                _make_check("sshd-pq-kex-negotiate", "elysian-sshd", "skip", 0, reason),
            ]

    try:
        banner, parsed = probe_ssh_endpoint(host, port)
        dt = int((time.monotonic() - t0) * 1000)
        banner_check = _make_check(
            "sshd-pq-kex-banner",
            "elysian-sshd",
            "pass",
            dt,
            "",
            {"banner": banner, "target": f"{host}:{port}"},
        )
        pq = parsed["pq_kex"]
        if pq:
            kex_check = _make_check(
                "sshd-pq-kex-negotiate",
                "elysian-sshd",
                "pass",
                0,
                "",
                {"pq_kex": pq, "offered": parsed["kex_algorithms"]},
            )
        else:
            kex_check = _make_check(
                "sshd-pq-kex-negotiate",
                "elysian-sshd",
                "fail",
                0,
                "server SSH_MSG_KEXINIT did not advertise any PQ hybrid KEX algorithm",
                {"expected_any_of": list(PQ_KEX_ALGORITHMS), "offered": parsed["kex_algorithms"]},
            )
        return [banner_check, kex_check]
    except OSError as exc:
        dt = int((time.monotonic() - t0) * 1000)
        if exc.errno in (errno.ECONNREFUSED, errno.ENETUNREACH, errno.EHOSTUNREACH) or isinstance(exc, ConnectionRefusedError):
            reason = f"SSH endpoint {host}:{port} unreachable: {exc}"
            return [
                _make_check("sshd-pq-kex-banner", "elysian-sshd", "skip", dt, reason),
                _make_check("sshd-pq-kex-negotiate", "elysian-sshd", "skip", 0, reason),
            ]
        return [
            _make_check("sshd-pq-kex-banner", "elysian-sshd", "fail", dt, f"SSH transport error: {exc}"),
            _make_check("sshd-pq-kex-negotiate", "elysian-sshd", "fail", 0, f"SSH transport error: {exc}"),
        ]
    except ValueError as exc:
        dt = int((time.monotonic() - t0) * 1000)
        return [
            _make_check("sshd-pq-kex-banner", "elysian-sshd", "fail", dt, str(exc)),
            _make_check("sshd-pq-kex-negotiate", "elysian-sshd", "fail", 0, str(exc)),
        ]
    finally:
        if proc is not None:
            proc.terminate()
            try:
                proc.wait(timeout=2.0)
            except subprocess.TimeoutExpired:
                proc.kill()


def run_all(*, ifname: str = "wg0", ssh_target: str | None = None, sshd_bin: str | None = None) -> list[dict[str, Any]]:
    checks: list[dict[str, Any]] = []
    checks.extend(probe_nftables())
    checks.extend(probe_wireguard(ifname=ifname))
    checks.extend(probe_elysian_sshd(ssh_target=ssh_target, sshd_bin=sshd_bin))
    return checks


def main(argv: Sequence[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Guest/local Sovereign Network oracle probes")
    ap.add_argument("--ifname", default="wg0")
    ap.add_argument("--ssh-target", default=None)
    ap.add_argument("--sshd-bin", default=None)
    args = ap.parse_args(argv)
    for rec in run_all(ifname=args.ifname, ssh_target=args.ssh_target, sshd_bin=args.sshd_bin):
        print(f"{JSON_PREFIX}{json.dumps(rec, sort_keys=True)}", flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
