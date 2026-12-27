# SPDX-License-Identifier: BSD-3-Clause
# Copyright (c) 2026, an0n-b1nary. See LICENSE for full terms.
"""Plain text and links in game output, as clients receive them."""

from html.parser import HTMLParser

from django.test import SimpleTestCase
from evennia.server.portal.mxp import mxp_parse
from evennia.utils.ansi import parse_ansi, strip_ansi
from evennia.utils.text2html import parse_html

from evennia_links.game_text import command_link, plain, web_link

TEXTS = (
    "O'Neil",
    "|rred|n",
    "||rred",
    "|lcwho|ltclick|le",
    "||lcwho||ltclick||le",
    "|||lcwho|||ltclick|||le",
    "|luhttp://example.com|ltclick|le",
    "|{lcwho|{ltclick|{le",
    "{{lcwho{{ltclick{{le",
    "|l|lcwho|l|ltclick|l|le",
    "|lc",
    "ends with |",
    "ends with ||",
    "ends with {",
    "back\\slash",
    'a "quoted" <b>&amp;',
    "|[r|=a|123|#ff0000",
    "É and 猫",
)


class Links(HTMLParser):
    """Every link and attribute in webclient output, and the text around them."""

    def __init__(self, source):
        super().__init__()
        self.links, self.text = [], ""
        self.feed(source)
        self.close()

    def handle_starttag(self, tag, attrs):
        if tag == "a":
            self.links.append(dict(attrs))

    def handle_data(self, data):
        self.text += data


def webclient(text):
    return Links(parse_html(text))


def telnet(text):
    return mxp_parse(parse_ansi(text, mxp=True))


class TestPlain(SimpleTestCase):
    def test_text_is_shown_as_written(self):
        for text in ("O'Neil", "|rred|n", "{{x{", "a||b", 'say "hi" <b>', "ends with |", "É 猫"):
            with self.subTest(text=text):
                self.assertEqual(webclient(plain(text)).text, text)
                self.assertEqual(strip_ansi(plain(text)), text)

    def test_text_stays_text(self):
        for text in TEXTS:
            with self.subTest(text=text):
                if "example.com" not in text:  # the webclient links an address by itself
                    self.assertEqual(webclient(plain(text)).links, [])
                self.assertNotIn("<SEND", telnet(plain(text)))
                self.assertNotIn("<A ", telnet(plain(text)))

    def test_text_beside_a_link(self):
        for text in TEXTS:
            with self.subTest(text=text):
                shown = f"{plain(text)} {command_link('+who', 'who')}"
                self.assertEqual(telnet(shown).count("<SEND"), 1)
                self.assertIn('<SEND HREF="+who">who', telnet(shown))

    def test_one_line(self):
        self.assertEqual(plain("a\nb\tc\x1b[31md\x00e\u2028f"), "a b c [31md e f")

    def test_other_values(self):
        self.assertEqual(plain(12), "12")
        self.assertEqual(plain(""), "")


class TestCommandLink(SimpleTestCase):
    def test_a_link_types_the_command(self):
        for name in ("Ana", "O'Neil", "Ana Maria", "É 猫", "a=b", "100%", "Dr. Ana", "Wwwanda"):
            with self.subTest(name=name):
                shown = command_link(f"+calendar/list by={name}", name)
                (link,) = webclient(shown).links
                self.assertEqual(
                    link["onclick"],
                    f'Evennia.msg("text",["+calendar/list by={name}"],{{}});return false;',
                )
                self.assertEqual(webclient(shown).text, name)
                self.assertIn(f'<SEND HREF="+calendar/list by={name}">{name}', telnet(shown))

    def test_other_characters_leave_the_label(self):
        for name in (
            *("a|b", "a<b", "a>b", "a&b", 'a"b', "a\\b", "a;b", "a{b", "a{{b", "a\nb", "a\x00b"),
            *("a\u2028b", "www.example.com", "http://example.com/a=b", "x ftp.example.com"),
        ):
            with self.subTest(name=name):
                shown = command_link(f"+calendar/list by={name}", name)
                self.assertEqual(shown, plain(name))
                self.assertFalse(any("onclick" in link for link in webclient(shown).links))
                self.assertNotIn("<SEND", telnet(shown))

    def test_the_label_is_plain_text(self):
        for label in TEXTS:
            with self.subTest(label=label):
                shown = command_link("+who", label)
                self.assertEqual(telnet(shown).count("<SEND"), 1)
                self.assertIn('<SEND HREF="+who">', telnet(shown))
                clicks = [link["onclick"] for link in webclient(shown).links if "onclick" in link]
                self.assertEqual(clicks, ['Evennia.msg("text",["+who"],{});return false;'])


class TestWebLink(SimpleTestCase):
    url = "https://example.com/calendar/list/?by=Ana+B&past=1"

    def test_a_link_opens_the_address(self):
        shown = web_link(self.url, "open it")
        (link,) = webclient(shown).links
        self.assertEqual(link["href"], self.url)
        self.assertEqual(webclient(shown).text, "open it")

    def test_a_client_without_links_shows_the_address(self):
        self.assertEqual(strip_ansi(web_link(self.url, "open it")), self.url)

    def test_a_bad_address_leaves_the_label(self):
        for url in ('/a"b', "/a|b", "/a b", "/a<b", "/a\nb"):
            with self.subTest(url=url):
                self.assertEqual(web_link(url, "open it"), "open it")
