"""QR codes drawn with half blocks: two QR rows per terminal row, scannable by a phone."""
from __future__ import annotations

import qrcode


def render(data: str, border: int = 2) -> str:
    qr = qrcode.QRCode(border=border, error_correction=qrcode.constants.ERROR_CORRECT_M)
    qr.add_data(data)
    qr.make(fit=True)
    m = qr.get_matrix()
    if len(m) % 2:
        m.append([False] * len(m[0]))
    lines = []
    # Light modules are drawn as filled blocks so the code reads on dark terminals too.
    for top, bottom in zip(m[0::2], m[1::2]):
        row = []
        for t, b in zip(top, bottom):
            if not t and not b:
                row.append("█")
            elif not t and b:
                row.append("▀")
            elif t and not b:
                row.append("▄")
            else:
                row.append(" ")
        lines.append("".join(row))
    return "\n".join(lines)
