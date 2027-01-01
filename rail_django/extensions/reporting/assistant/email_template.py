"""Simple HTML and plain-text email templates for shared report assistant exports."""

from __future__ import annotations

from datetime import datetime
from typing import Any, Optional

from django.utils.html import escape


def format_file_size(size_bytes: int) -> str:
    if size_bytes < 1024:
        return f"{size_bytes} o"
    if size_bytes < 1024 * 1024:
        return f"{max(1, round(size_bytes / 1024))} Ko"
    return f"{size_bytes / (1024 * 1024):.1f}".replace(".", ",") + " Mo"


def render_share_email(
    *,
    title: str,
    sender_name: str,
    generated_at: datetime,
    summary_lines: list[str] = (),  # type: ignore[assignment]
    columns: list[dict[str, Any]] = (),  # type: ignore[assignment]
    rows: list[list[Any]] = (),  # type: ignore[assignment]
    total: Optional[list[Any]] = None,
    filename: str,
    file_size_bytes: int,
    message: str = "",
    truncated_notice: str = "",
    app_name: str = "Assistant d'états IA",
    app_url: str = "",
    signature: str = "",
) -> tuple[str, str]:
    """Return a simple ``(text_body, html_body)`` for a shared report email."""
    date_label = generated_at.strftime("%d/%m/%Y")
    time_label = generated_at.strftime("%H:%M")
    size_label = format_file_size(file_size_bytes)
    clean_message = (message or "").strip()
    footer_brand = signature or app_name

    # Plain-text version
    text_lines = [
        "Bonjour,",
        "",
        f"{sender_name} vous partage l'état « {title} » (généré le {date_label} à {time_label}).",
    ]
    if clean_message:
        text_lines.extend(["", clean_message])
    if truncated_notice:
        text_lines.extend(["", f"Attention : {truncated_notice}"])
    text_lines.extend(
        [
            "",
            f"Vous trouverez l'état en pièce jointe : {filename} ({size_label}).",
            "",
            "Cordialement,",
            footer_brand,
        ]
    )
    text_body = "\n".join(text_lines)

    # HTML version
    message_html = ""
    if clean_message:
        formatted_msg = escape(clean_message).replace("\n", "<br>")
        message_html = (
            '<div style="margin-top:16px;padding:12px 16px;background-color:#f8fafc;'
            'border-left:3px solid #1d4ed8;border-radius:0 6px 6px 0;'
            'font-size:14px;line-height:1.55;color:#1e293b;">'
            f"{formatted_msg}"
            "</div>"
        )

    warning_html = ""
    if truncated_notice:
        warning_html = (
            '<div style="margin-top:16px;padding:10px 14px;background-color:#fffbeb;'
            'border:1px solid #fcd34d;border-radius:6px;font-size:12px;line-height:1.45;color:#92400e;">'
            f"<strong>Attention :</strong> {escape(truncated_notice)}"
            "</div>"
        )

    html_body = (
        "<!DOCTYPE html>"
        '<html lang="fr"><head><meta charset="utf-8">'
        '<meta name="viewport" content="width=device-width,initial-scale=1">'
        f"<title>{escape(title)}</title>"
        "</head>"
        '<body style="margin:0;padding:0;background-color:#f1f5f9;'
        "font-family:-apple-system,BlinkMacSystemFont,'Segoe UI',Roboto,Arial,sans-serif;color:#0f172a;\">"
        '<table role="presentation" cellpadding="0" cellspacing="0" border="0" width="100%" '
        'style="background-color:#f1f5f9;padding:24px 12px;">'
        '<tr><td align="center">'
        '<table role="presentation" cellpadding="0" cellspacing="0" border="0" width="100%" '
        'style="max-width:560px;background-color:#ffffff;border:1px solid #e2e8f0;border-radius:8px;overflow:hidden;">'
        # Header
        '<tr><td style="background-color:#1e3a8a;padding:18px 24px;">'
        f'<div style="font-size:11px;font-weight:700;text-transform:uppercase;letter-spacing:0.06em;color:#bfdbfe;margin-bottom:4px;">{escape(app_name)}</div>'
        f'<div style="font-size:18px;font-weight:700;line-height:1.3;color:#ffffff;">{escape(title)}</div>'
        "</td></tr>"
        # Body
        '<tr><td style="padding:22px 24px;">'
        '<p style="margin:0;font-size:14px;line-height:1.55;color:#1e293b;">Bonjour,</p>'
        '<p style="margin:10px 0 0 0;font-size:14px;line-height:1.55;color:#1e293b;">'
        f"<strong>{escape(sender_name)}</strong> vous partage l'état "
        f"<strong>«&nbsp;{escape(title)}&nbsp;»</strong>, "
        f"généré le {escape(date_label)} à {escape(time_label)}."
        "</p>"
        f"{message_html}"
        f"{warning_html}"
        '<div style="margin-top:18px;padding:11px 14px;background-color:#f0f9ff;'
        'border:1px solid #bae6fd;border-radius:6px;font-size:13px;line-height:1.45;color:#0c4a6e;">'
        f"<strong>Pièce jointe :</strong> {escape(filename)} "
        f'<span style="color:#0369a1;">({escape(size_label)})</span>'
        "</div>"
        "</td></tr>"
        # Footer
        '<tr><td style="padding:14px 24px;background-color:#f8fafc;border-top:1px solid #e2e8f0;'
        'font-size:12px;line-height:1.5;color:#64748b;">'
        f'Cordialement,<br><strong style="color:#475569;">{escape(footer_brand)}</strong>'
        "</td></tr>"
        "</table>"
        "</td></tr></table>"
        "</body></html>"
    )
    return text_body, html_body


__all__ = ["format_file_size", "render_share_email"]
