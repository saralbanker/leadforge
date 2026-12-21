"""Recognize only representations that reconstruct the approved SMTP bytes."""

import re

from .store import Denied
from .synthetic import digest

TRACE_HEADER = re.compile(
    rb'(Received|Return-Path|DKIM-Signature|Authentication-Results|X-Received|'
    rb'X-Google-(?:DKIM-Signature|Smtp-Source)|X-Gm-Message-State|'
    rb'ARC-(?:Seal|Message-Signature|Authentication-Results)):([\t -~]*)',
    re.IGNORECASE,
)
CONTINUATION = re.compile(rb'[ \t][\t -~]*')


def correlate(raw, approved_sha256, sender):
    """Identify the transformation, retaining both the original and provider digests."""
    if digest(raw) == approved_sha256:
        return "exact"
    lf = b"\r" not in raw and b"\n" in raw
    if lf:
        raw = raw.replace(b"\n", b"\r\n")
        if digest(raw) == approved_sha256:
            return "uniform-lf"
    headers, separator, _ = raw.partition(b"\r\n\r\n")
    if separator:
        offset = 0
        lines = iter(headers.split(b"\r\n"))
        line = next(lines, None)
        for _ in range(32):
            match = TRACE_HEADER.fullmatch(line) if line is not None else None
            if match is None:
                break
            name, value = match.groups()
            if name.lower() == b"return-path" and value.strip() != b"<" + sender.encode("ascii") + b">":
                break
            offset += len(line) + 2
            line = next(lines, None)
            while line is not None and CONTINUATION.fullmatch(line):
                if name.lower() == b"return-path":
                    raise Denied("Folded Return-Path cannot prove the SMTP envelope")
                offset += len(line) + 2
                line = next(lines, None)
            if line is not None and digest(raw[offset:]) == approved_sha256:
                return "prefixed-trace+uniform-lf" if lf else "prefixed-trace"
    raise Denied("Sent representation does not reconstruct the reserved payload")
