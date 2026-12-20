"""Secret redaction: what a review of #212 found after it was merged.

- a long run of keyword-like text made the pass quadratic (100 s at 200 KB);
- "pin" as a verb, a standard's name and "clave" as an adjective took
  ordinary text;
- a qualifier between the keyword and a letter-and-digit value, the keyword
  after the number in the four new languages, other separators between digit
  groups and a few compound keywords still leaked.
"""
import time
import unittest

from workspace_daemon.chat_text import redact_secrets

MARK = "[REDACTED]"


class Base(unittest.TestCase):
    def hidden(self, text, secret):
        out = redact_secrets(text)
        self.assertIn(MARK, out, text)
        self.assertNotIn(secret, out, text)

    def kept(self, text):
        self.assertEqual(redact_secrets(text), text)


class CostTest(Base):
    def test_a_long_run_of_keywords_stays_linear(self):
        # each keyword used to scan the rest of the run for a value
        for unit in ("pin-", "senha ", "password a1-", "code-"):
            text = unit * 50000 + "1"
            started = time.monotonic()
            redact_secrets(text)
            self.assertLess(time.monotonic() - started, 5, unit)

    def test_a_line_of_adjective_uses_is_read_once(self):
        text = "es clave: " * 20000 + "la clave: girasol"
        started = time.monotonic()
        out = redact_secrets(text)
        self.assertLess(time.monotonic() - started, 5)
        self.assertTrue(out.endswith("la clave: " + MARK))

    def test_the_window_changes_nothing_a_value_could_be(self):
        # 40 letters and digits is the most a value has, however it is split
        run = "a1-" * 40
        self.assertEqual(redact_secrets("password " + run), "password " + run)
        self.hidden("password " + "a1-" * 10 + "z9", "a1-a1")
        longest = "-".join("a1b2c3d4e5"[i % 10] for i in range(40))
        self.assertEqual(redact_secrets(f"password {longest} ok"),
                         f"password {MARK} ok")
        self.assertEqual(redact_secrets(f"password {longest}-x ok"),
                         f"password {longest}-x ok")


class KeptTest(Base):
    def test_pin_as_a_verb_keeps_the_id_after_it(self):
        self.kept("please pin PROJ-4821 in the channel")
        self.kept("pin the Q4-2026 roadmap")
        # a PIN is still a number, and any other value after it still goes
        self.hidden("PIN 4821", "4821")
        self.hidden("pin: PROJ-4821", "PROJ-4821")
        self.hidden("PIN A1B2C3D4", "A1B2C3D4")
        self.hidden("PIN X7K9-2MQ4", "2MQ4")
        # the noun, by its capitals or by the word before it
        self.hidden("bank PIN TAN-482913", "482913")
        self.hidden("wifi pin WPS-4821", "4821")
        self.hidden("my pin AB-482913", "482913")
        self.hidden("pin for the gate GT-4821", "4821")
        self.hidden("lock combo R24-L16-R08", "L16")

    def test_a_standards_name_is_not_a_code(self):
        self.kept("security code ISO27001")
        self.hidden("security code X7K9-2MQ4", "2MQ4")
        self.hidden("access code EN482913", "482913")
        self.hidden("access code PCI482913", "482913")
        self.hidden("gift card code RFC48213", "48213")
        self.hidden("voucher code ISO4821", "ISO4821")

    def test_clave_as_an_adjective_keeps_the_line(self):
        self.kept("Palabra clave: marketing digital")
        self.kept("Fecha clave: 15 de marzo, reunión con el cliente")
        self.kept("Objetivo 2026 clave: crecer")
        self.kept("fecha clave 2026")
        self.kept("reunión 2026 es la clave del éxito")
        self.kept("El 2026 es clave: vamos a crecer")

    def test_clave_anywhere_else_is_a_label_and_takes_its_value(self):
        self.hidden("clave: perro1234", "perro1234")
        self.hidden("La clave: perrito", "perrito")
        self.hidden("tu clave: 4821", "4821")
        self.hidden("clave de acceso: uno dos tres", "uno dos tres")
        self.hidden("Su clave temporal es 482913", "482913")
        # whatever stands around it or follows the value
        self.hidden("*Clave:* girasol", "girasol")
        self.hidden("Usuario: admin / Clave: girasol", "girasol")
        self.hidden("Clave: girasol \U0001f642", "girasol")
        self.hidden("Clave: mi perro Toby", "Toby")
        self.hidden("usuario admin clave: girasol", "girasol")
        self.hidden("4821 - clave: girasol", "girasol")
        # a noun a credential belongs to, or one on the line above
        # somebody's secret word
        self.hidden("Mi palabra clave: girasol", "girasol")
        self.hidden("tu palabra clave: girasol", "girasol")
        self.hidden("Wifi clientes clave: bienvenido", "bienvenido")
        self.hidden("Wifi sala de reuniones clave: girasol", "girasol")
        self.hidden("Te mando los datos\nclave: Girasol2024", "Girasol2024")
        self.hidden("Zoom de la reunión\nClave: 482913", "482913")
        self.hidden("Estas son las fechas\nClave: girasol", "girasol")
        self.hidden("Mira este punto\tClave: girasol", "girasol")

    def test_another_label_on_an_adjective_line_is_still_read(self):
        self.assertEqual(
            redact_secrets("Palabra clave: oferta. Contraseña: girasol"),
            "Palabra clave: oferta. Contraseña: " + MARK)
        self.assertEqual(
            redact_secrets("Fecha clave: lunes, senha: girassol"),
            "Fecha clave: lunes, senha: " + MARK)

    def test_kennwort_takes_its_line(self):
        # also a payment reference ("Kennwort: Spende ..."), which is lost:
        # a password of plain words cannot be told from one
        self.hidden("Kennwort: Sommer2024!", "Sommer2024")
        self.hidden("Ihr Kennwort: geheim", "geheim")
        self.hidden("*Kennwort:* Blumenwiese", "Blumenwiese")
        self.hidden("Kennwort: Blumenwiese, bitte nicht weitergeben",
                    "Blumenwiese")
        self.hidden("Kennwort: Müller2024 bitte merken", "Müller2024")

    def test_a_preposition_before_another_noun_still_ends_the_gap(self):
        self.kept("a senha do servidor01 está no cofre")
        self.kept("the password to server01 is in the vault")
        self.kept("le mot de passe est dans le coffre")
        self.kept("mi contraseña es segura, no te preocupes")
        self.kept("la red wifi2 es lenta")
        # after the wifi, without "est" or a colon, comes its name
        self.kept("Le mot de passe du wifi Livebox-4F2A est sur le frigo")

    def test_a_file_name_or_a_version_is_not_a_value(self):
        self.kept("password file2.txt is on the drive")
        self.kept("passcode ios17.4.1 update broke it")
        self.assertEqual(redact_secrets("is the password Abcd1234?"),
                         "is the password " + MARK + "?")

    def test_a_run_too_long_for_a_value_still_gives_up_its_first_piece(self):
        tail = "_this_is_the_wifi_password_for_the_office_upstairs"
        self.assertEqual(redact_secrets("password Xk7Qp29m" + tail),
                         "password " + MARK + tail)

    def test_a_year_or_a_room_before_the_keyword_stays(self):
        self.kept("Seit 2023 ist das Passwort für das WLAN geändert")
        self.kept("En 2024 la contraseña del wifi cambió")
        self.kept("Zimmer 412 das Passwort für das WLAN steht auf der Karte")
        self.kept("482913 es tu código de reserva")
        self.kept("482913 es tu código de descuento")
        self.kept("404 es el código de error")
        self.kept("7891 est le code du cours")
        self.kept("Seit 2023 ist Ihr Passwort abgelaufen")
        self.kept("Zimmer 4120 ist Ihr Passwort für das WLAN")

    def test_a_range_is_not_a_split_code(self):
        self.kept("Code 10\u201312 Uhr")
        self.kept("intercom 12\u201314")

    def test_ordinary_numbers_are_untouched(self):
        self.kept("llámame al 054-000-0000")
        self.kept("código postal 28013")
        self.kept("code promo SUMMER20")
        self.kept("ES2015 es el estándar")
        self.kept("order 1234-5678-901 shipped")


class HiddenTest(Base):
    def test_a_qualifier_between_keyword_and_value(self):
        self.hidden("Sua senha temporária é Xk7Qp29m", "Xk7Qp29m")
        self.hidden("Votre mot de passe temporaire est Xk7Qp29m", "Xk7Qp29m")
        self.hidden("La contraseña del wifi es perro1234", "perro1234")
        self.hidden("senha do wifi: casa2024", "casa2024")

    def test_a_value_with_symbols_goes_whole(self):
        self.assertEqual(redact_secrets("A sua senha é Abc#1234!"),
                         "A sua senha é " + MARK)
        self.assertEqual(redact_secrets("A sua senha é Abcd12#xyz99"),
                         "A sua senha é " + MARK)
        # the full stop of the sentence stays
        self.assertEqual(redact_secrets("A senha é Abcd1234. Obrigado"),
                         "A senha é " + MARK + ". Obrigado")

    def test_the_keyword_after_the_number(self):
        self.hidden("482913 es tu código de verificación", "482913")
        self.hidden("482913 é o seu código de verificação", "482913")
        self.hidden("482913 ist Ihr Bestätigungscode", "482913")
        self.hidden("Hola! 482913 es tu código de verificación", "482913")
        self.hidden("G-482913 é seu código de verificação do Google",
                    "482913")

    def test_other_separators_between_digit_groups(self):
        for sep in ("\u00a0", "\u202f", "\u2009", "\u2010", "\u2011"):
            text = f"senha de acesso 1234{sep}5678{sep}9012"
            out = redact_secrets(text)
            self.assertEqual(out, "senha de acesso " + MARK, repr(sep))

    def test_a_dash_variant_before_a_number_hides_nothing(self):
        # the other passes do not read it as "-"
        for dash in ("\u2013", "\u2011", "\u2010"):
            self.assertEqual(
                redact_secrets(f"my card{dash}4111 1111 1111 1111"),
                f"my card{dash}{MARK}", repr(dash))
            self.hidden(f"Door{dash}4821 is the code", "4821")

    def test_a_shorter_last_group_belongs_to_the_code(self):
        self.assertEqual(redact_secrets("access code 1234-5678-901"),
                         "access code " + MARK)
        self.assertEqual(
            redact_secrets("access code 123456-123456-123456-123456-12"),
            "access code " + MARK)

    def test_compound_and_missing_keywords(self):
        self.hidden("Ihr Verifizierungscode lautet 482913", "482913")
        self.hidden("Einmalpasswort: 482913", "482913")
        self.hidden("Votre code de validation est 482913", "482913")
        self.hidden("contrasen\u0303a: perrito", "perrito")


if __name__ == "__main__":
    unittest.main()
