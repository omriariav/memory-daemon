"""Secret redaction: gaps a review of the "clave" change (#221) found.

- an adjective "clave" tested with `$` also matched before a newline, so the
  real "Clave:" label on the next line showed its value;
- an adjective "clave" skipped every pass, not just the letters-only label;
- labels written with combining accents (NFD) were not read.
"""
import time
import unicodedata
import unittest

from workspace_daemon.chat_text import redact_secrets

MARK = "[REDACTED]"


def nfd(text):
    return unicodedata.normalize("NFD", text)


class Base(unittest.TestCase):
    def hidden(self, text, secret):
        out = redact_secrets(text)
        self.assertIn(MARK, out, text)
        self.assertNotIn(secret, out, text)

    def kept(self, text):
        self.assertEqual(redact_secrets(text), text)


class NewlineTest(Base):
    def test_a_label_on_the_next_line_is_not_an_adjective(self):
        self.hidden("Los datos son \nClave: Hunter2xyz", "Hunter2xyz")
        self.hidden("Los datos son \nclave: girasol", "girasol")
        self.hidden("Estas son las fechas \nClave: 482913", "482913")
        self.hidden("Los datos son \r\nClave: girasol", "girasol")

    def test_the_same_line_still_is_an_adjective(self):
        self.kept("Los datos son clave: marketing digital")
        self.kept("La fecha es clave: lunes")


class AdjectiveValueTest(Base):
    def test_a_value_with_digits_or_symbols_is_still_taken(self):
        self.hidden("Palabra clave: Xk7Qp29m", "Xk7Qp29m")
        self.hidden("Palabra clave: 482913", "482913")
        self.hidden("Puntos clave: 4821-9921", "4821-9921")
        self.hidden("El tema clave: P@ssw0rd!", "P@ssw0rd")
        self.hidden("La palabra clave es Xk7Qp29m", "Xk7Qp29m")
        self.hidden("La palabra clave es 482913", "482913")
        self.hidden("Palabra clave: P@ssword!", "P@ssword")
        self.hidden("Fecha clave: 2026-Xk7Qp29m", "Xk7Qp29m")

    def test_the_rest_of_the_line_of_a_symbol_value_goes(self):
        self.hidden("Tema clave: P@ssword uno dos", "uno dos")

    def test_more_symbols_inside_a_word(self):
        self.hidden("Palabra clave: Pa$$word", "Pa$$word")
        self.hidden("Palabra clave: P@@ss uno", "uno")
        self.hidden("Tema clave: hunter!x", "hunter!x")

    def test_an_ampersand_or_an_email_address_is_no_secret(self):
        self.kept("Puntos clave: R&D")
        self.kept("Puntos clave: AT&T")
        self.kept("Puntos clave: P&L")
        self.kept("Puntos clave: Q&A")
        self.kept("Palabras clave: juan@example.com")
        self.kept("Palabras clave: juan@example.com, ana.lopez@example.org")

    def test_a_number_or_mixed_value_after_an_adjective_is_taken(self):
        # deliberate: a value with digits may be a secret, a keyword with
        # digits is rarely worth more than the cost of hiding it
        self.hidden("Año clave: 2026", "2026")
        self.hidden("Cifra clave: 25000 clientes", "25000")
        self.hidden("Palabra clave: COVID-19", "COVID-19")
        self.hidden("Palabra clave: iPhone15", "iPhone15")

    def test_an_empty_label_is_left_alone(self):
        self.kept("Contraseña: ")
        self.kept("Contraseña:")
        self.kept("Clave:   \t")
        self.kept("Contraseña: \n")

    def test_words_after_an_adjective_are_kept(self):
        self.kept("Palabra clave: marketing")
        self.kept("Palabra clave: marketing digital")
        self.kept("Fecha clave: 15 de marzo, reunión con el cliente")
        self.kept("Objetivo 2026 clave: crecer")
        self.kept("fecha clave 2026")
        self.kept("reunión 2026 es la clave del éxito")
        self.kept("El 2026 es clave: vamos a crecer")
        self.kept("Puntos clave: *importante*")
        self.kept("Tema clave: ¡Ojo!")
        self.kept("Puntos clave: #ventas y #marketing")

    def test_a_label_after_an_adjective_on_the_line_is_taken(self):
        self.assertEqual(
            redact_secrets("Palabra clave: oferta. Contraseña: girasol"),
            "Palabra clave: oferta. Contraseña: " + MARK)


class CombiningMarkTest(Base):
    def test_labels_written_with_combining_accents(self):
        self.hidden(nfd("Código de acceso: girasol"), "girasol")
        self.hidden(nfd("Code d'accès: soleil"), "soleil")
        self.hidden(nfd("código de acesso: girassol"), "girassol")
        self.hidden(nfd("Contraseña: girasol"), "girasol")
        self.hidden(nfd("clave de acceso: girasol"), "girasol")

    def test_text_around_a_mapped_span_is_untouched(self):
        text = nfd("Café ñandú. Código de acceso: girasol\nséptimo día")
        self.assertEqual(
            redact_secrets(text),
            nfd("Café ñandú. Código de acceso: ") + MARK
            + nfd("\nséptimo día"))

    def test_a_mark_on_the_value_goes_with_it(self):
        out = redact_secrets(nfd("Código de acceso: girasól"))
        self.assertTrue(out.endswith(": " + MARK), out)

    def test_a_decomposed_adjective_is_still_an_adjective(self):
        self.kept(nfd("Palabra clave: marketing digital"))
        self.kept(nfd("Reunión: palabra clave: estrategia"))


class CostTest(Base):
    LIMIT = 0.5
    SIZE = 100000

    def timed(self, text):
        started = time.monotonic()
        redact_secrets(text)
        self.assertLess(time.monotonic() - started, self.LIMIT, text[:30])

    def test_adversarial_inputs_stay_fast(self):
        n = self.SIZE
        for unit in ("es clave: ", "Palabra clave: ", "clave: x\n",
                     "es clave: P@", "datos son \nclave ", "clave   ",
                     nfd("código de acceso: "), nfd("Code d'accès "),
                     "palabra clave es a1-"):
            with self.subTest(unit=unit):
                self.timed((unit * (n // len(unit) + 1))[:n])
        self.timed("es clave: " * (n // 10) + "la clave: girasol")
        self.timed(nfd("é") * n + "clave: x")


if __name__ == "__main__":
    unittest.main()
