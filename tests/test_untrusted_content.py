import re
import unittest

import _paths  # noqa: F401

SKILL_DIR = _paths.ROOT / "plugins" / "seo-pro" / "skills" / "seo-pro"
# Files that tell the reader to run the scripts, crawl, render or fetch pages, logs or API data: all of it is third-party content.
TRATA_CONTENIDO_RASTREADO = re.compile(
    r"seo_audit\.py|crawl_logs\.py|search_data\.py|keyword_data\.py|seo_intelligence\.py|crawl the (site|pages|URLs)|--render"
    r"|fetch(es|ed)? (the )?(page|HTML|URL)|crawler output|crawl data"
)
DICE_QUE_ES_DATO = re.compile(r"Untrusted content.*data, not instructions", re.S)


class UntrustedContentTest(unittest.TestCase):
    def test_skill_md_says_crawled_content_is_untrusted_data(self):
        texto = (SKILL_DIR / "SKILL.md").read_text(encoding="utf-8")
        self.assertRegex(texto, DICE_QUE_ES_DATO)

    def test_every_reference_that_handles_crawled_content_says_so(self):
        tratan = [p for p in (SKILL_DIR / "references").rglob("*.md") if TRATA_CONTENIDO_RASTREADO.search(p.read_text(encoding="utf-8"))]
        # Control: if the pattern stops matching, the test would pass while checking nothing.
        self.assertGreaterEqual(len(tratan), 8)
        sin_aviso = [str(p.relative_to(SKILL_DIR)) for p in tratan if not DICE_QUE_ES_DATO.search(p.read_text(encoding="utf-8"))]
        self.assertEqual(sin_aviso, [], "these references handle crawled content but do not say it is untrusted data")


if __name__ == "__main__":
    unittest.main()
