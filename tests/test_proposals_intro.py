from taxdome_tool.proposals import intro_text_to_html, html_to_text, unresolved_shortcodes


def test_intro_text_to_html_round_trips_and_escapes():
    text = ("Summary of Services:\nReturn(s) Included:\n- 2026 - A & B, LLC - $1,500\n\n"
            "Payment Terms:\n- $500 Deposit\n- Remainder Due on Delivery\n\n"
            "Scope Details:\n# of Partners $50 x 3 = 150\n\n"
            "Please note that any bookkeeping efforts required are not in scope.")
    html = intro_text_to_html(text)
    assert "A &amp; B" in html
    assert "<script" not in intro_text_to_html("<script>x</script>")
    assert "background-color: rgb(255, 255, 0)" in html
    out = html_to_text(html)
    assert "- 2026 - A & B, LLC - $1,500" in out
    assert "# of Partners $50 x 3 = 150" in out
    assert unresolved_shortcodes(out) == []
