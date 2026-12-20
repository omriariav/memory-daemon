"""Secret redaction: what a review of #212 found after it was merged.

- a long run of keyword-like text made the pass quadratic (100 s at 200 KB);
- "pin" as a verb, a standard's name and two ambiguous labels ("clave",
  "Kennwort") took ordinary text;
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

    def test_a_run_longer_than_any_value_is_not_one(self):
        run = "a1-" * 40
        self.assertEqual(redact_secrets("password " + run), "password " + run)
        self.hidden("password " + "a1-" * 10 + "z9", "a1-a1")


class KeptTest(Base):
    def test_pin_as_a_verb_keeps_the_id_after_it(self):
        self.kept("please pin PROJ-4821 in the channel")
        self.kept("pin the Q4-2026 roadmap")
        # a PIN is still a number, and a labelled value still goes
        self.hidden("PIN 4821", "4821")
        self.hidden("pin: PROJ-4821", "PROJ-4821")

    def test_a_standards_name_is_not_a_code(self):
        self.kept("security code ISO27001")
        self.hidden("security code X7K9-2MQ4", "2MQ4")

    def test_clave_as_an_adjective_keeps_the_line(self):
        self.kept("Palabra clave: marketing digital")
        self.kept("Fecha clave: 15 de marzo, reunión con el cliente")
        self.kept("Objetivo 2026 clave: crecer")
        self.kept("fecha clave 2026")
        self.kept("reunión 2026 es la clave del éxito")

    def test_clave_as_a_label_still_takes_its_value(self):
        self.hidden("clave: perro1234", "perro1234")
        self.hidden("La clave: perrito", "perrito")
        self.hidden("tu clave: 4821", "4821")
        self.hidden("clave de acceso: uno dos tres", "uno dos tres")
        self.hidden("Su clave temporal es 482913", "482913")

    def test_kennwort_as_a_payment_reference_keeps_the_line(self):
        self.kept("Kennwort: Spende Flutopfer, IBAN folgt")
        self.hidden("Kennwort: Sommer2024!", "Sommer2024")
        self.hidden("Ihr Kennwort: geheim", "geheim")

    def test_a_preposition_before_another_noun_still_ends_the_gap(self):
        self.kept("a senha do servidor01 está no cofre")
        self.kept("the password to server01 is in the vault")
        self.kept("le mot de passe est dans le coffre")
        self.kept("mi contraseña es segura, no te preocupes")
        self.kept("la red wifi2 es lenta")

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
        self.hidden("G-482913 é seu código de verificação do Google",
                    "482913")

    def test_other_separators_between_digit_groups(self):
        for sep in ("\u00a0", "\u202f", "\u2009", "\u2013", "\u2011"):
            text = f"senha de acesso 1234{sep}5678{sep}9012"
            out = redact_secrets(text)
            self.assertEqual(out, "senha de acesso " + MARK, repr(sep))

    def test_a_shorter_last_group_belongs_to_the_code(self):
        self.assertEqual(redact_secrets("access code 1234-5678-901"),
                         "access code " + MARK)

    def test_compound_and_missing_keywords(self):
        self.hidden("Ihr Verifizierungscode lautet 482913", "482913")
        self.hidden("Einmalpasswort: 482913", "482913")
        self.hidden("Votre code de validation est 482913", "482913")
        self.hidden("contrasen\u0303a: perrito", "perrito")


if __name__ == "__main__":
    unittest.main()
