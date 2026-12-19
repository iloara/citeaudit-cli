from __future__ import annotations

import io
import json
import tempfile
import unittest
import urllib.error
import urllib.parse
from contextlib import redirect_stdout
from pathlib import Path
from typing import Any, Dict, Optional
from unittest.mock import patch

from citeaudit.cli import main
from citeaudit.core import (
    audit_bibliography,
    format_audit_report,
    is_valid_doi_syntax,
    make_default_http_fetcher,
    parse_bibtex,
    parse_references,
)


def make_mock_registry_fetcher() -> Any:
    """
    Deterministic offline mock of CrossRef and OpenAlex REST endpoints covering:
    - Verified works (LeCun 2015 Nature via CrossRef; Vaswani 2017 NeurIPS via OpenAlex)
    - Retracted works (CrossRef update-to retraction + OpenAlex is_retracted=True)
    - 404 responses for AI-fabricated DOIs and non-existent titles
    """
    crossref_by_doi: Dict[str, Dict[str, Any]] = {
        "10.1038/nature14539": {
            "status": "ok",
            "message": {
                "DOI": "10.1038/nature14539",
                "title": ["Deep learning"],
                "author": [
                    {"given": "Yann", "family": "LeCun"},
                    {"given": "Yoshua", "family": "Bengio"},
                    {"given": "Geoffrey", "family": "Hinton"},
                ],
                "published-print": {"date-parts": [[2015, 5, 28]]},
                "container-title": ["Nature"],
            },
        },
        "10.1016/j. retracted.2021.001".replace(" ", ""): {
            "status": "ok",
            "message": {
                "DOI": "10.1016/j.retracted.2021.001",
                "title": [" miraculous room-temperature ambient superconductor ".strip()],
                "author": [{"given": "Ranga", "family": "Dias"}],
                "published-print": {"date-parts": [[2021, 3, 1]]},
                "container-title": ["Journal of Speculative Physics"],
                "update-to": [{"type": "retraction", "DOI": "10.1016/j.retracted.2023.999"}],
            },
        },
        "10.1000/oa-retracted-99": {
            "status": "ok",
            "message": {
                "DOI": "10.1000/oa-retracted-99",
                "title": [" clinical efficacy of synthetic compound xz-40 ".strip()],
                "author": [{"given": "Elena", "family": "Rostova"}],
                "published-print": {"date-parts": [[2020, 7, 12]]},
                "container-title": ["Clinical Trials Archive"],
            },
        },
    }

    openalex_by_doi: Dict[str, Dict[str, Any]] = {
        "10.1000/oa-retracted-99": {
            "id": "https://openalex.org/W99999999",
            "doi": "https://doi.org/10.1000/oa-retracted-99",
            "title": "clinical efficacy of synthetic compound xz-40",
            "publication_year": 2020,
            "is_retracted": True,
            "authorships": [{"author": {"display_name": "Elena Rostova"}}],
            "primary_location": {"source": {"display_name": "Clinical Trials Archive"}},
        },
    }

    def fetcher(url: str) -> Optional[Dict[str, Any]]:
        if url.startswith("https://api.crossref.org/works/"):
            encoded_doi = url.split("https://api.crossref.org/works/", 1)[1]
            doi = urllib.parse.unquote(encoded_doi).lower()
            for k, payload in crossref_by_doi.items():
                if k.lower() == doi:
                    return payload
            return None

        if url.startswith("https://api.openalex.org/works/https://doi.org/"):
            encoded_doi = url.split("https://api.openalex.org/works/https://doi.org/", 1)[1]
            doi = urllib.parse.unquote(encoded_doi).lower()
            for k, payload in openalex_by_doi.items():
                if k.lower() == doi:
                    return payload
            return None

        if url.startswith("https://api.crossref.org/works?query.bibliographic="):
            q = urllib.parse.unquote(url).lower()
            if "deep learning" in q and "quantum" not in q:
                return {
                    "status": "ok",
                    "message": {"items": [crossref_by_doi["10.1038/nature14539"]["message"]]},
                }
            if "deep residual learning for image recognition" in q:
                return {
                    "status": "ok",
                    "message": {
                        "items": [
                            {
                                "DOI": "10.1109/CVPR.2016.90",
                                "title": ["Deep Residual Learning for Image Recognition"],
                                "author": [
                                    {"given": "Kaiming", "family": "He"},
                                    {"given": "Xiangyu", "family": "Zhang"},
                                ],
                                "published-print": {"date-parts": [[2016, 6]]},
                                "container-title": ["2016 IEEE Conference on Computer Vision and Pattern Recognition (CVPR)"],
                            }
                        ]
                    },
                }
            return {"status": "ok", "message": {"items": []}}

        if url.startswith("https://api.openalex.org/works?search="):
            q = urllib.parse.unquote(url).lower()
            if "attention is all you need" in q:
                return {
                    "results": [
                        {
                            "id": "https://openalex.org/W2963403868",
                            "doi": "https://doi.org/10.48550/arXiv.1706.03762",
                            "title": "Attention Is All You Need",
                            "publication_year": 2017,
                            "is_retracted": False,
                            "authorships": [
                                {"author": {"display_name": "Ashish Vaswani"}},
                                {"author": {"display_name": "Noam Shazeer"}},
                            ],
                            "primary_location": {
                                "source": {"display_name": "Advances in Neural Information Processing Systems"}
                            },
                        }
                    ]
                }
            return {"results": []}

        return None

    return fetcher


class TestCiteAuditParsing(unittest.TestCase):
    def test_bibtex_parsing_handles_nested_braces_latex_accents_and_arxiv_eprint(self) -> None:
        bib = r"""
        @comment{This comment block must be ignored}
        @string{neurips = "NeurIPS"}

        @article{lecun2015deep,
          title = {Deep {L}earning \& \emph{Representations}},
          author = {LeCun, Yann and Bengio, Yoshua and Hinton, Geoffrey},
          journal = {Nature},
          year = 2015,
          doi = {https://doi.org/10.1038/nature14539}
        }

        @inproceedings{vaswani2017attention,
          title = "{Attention Is All You Need}",
          author = "Ashish Vaswani and Noam Shazeer and Lukasz Kaiser and Jakob Uszkoreit",
          booktitle = "Advances in Neural Information Processing Systems",
          year = "2017",
          eprint = {1706.03762v7},
          archivePrefix = {arXiv}
        }

        @article{muller2022accent,
          title = {Neural Operators by M{\"u}ller},
          author = {M{\"u}ller, Thomas and {\"O}zt{\"u}rk, Can},
          year = {2022}
        }
        """
        records = parse_bibtex(bib)
        self.assertEqual(len(records), 3)

        self.assertEqual(records[0].cite_key, "lecun2015deep")
        self.assertEqual(records[0].title, "Deep Learning & Representations")
        self.assertEqual(records[0].first_author_surname, "lecun")
        self.assertEqual(records[0].year, "2015")
        self.assertEqual(records[0].doi, "10.1038/nature14539")

        self.assertEqual(records[1].cite_key, "vaswani2017attention")
        self.assertEqual(records[1].first_author_surname, "vaswani")
        self.assertEqual(records[1].doi, "10.48550/arXiv.1706.03762")

        self.assertEqual(records[2].title, "Neural Operators by Muller")
        self.assertEqual(records[2].first_author_surname, "muller")

    def test_parses_raw_doi_lists_and_plaintext_references(self) -> None:
        doi_list = """
        10.1038/nature14539
        https://doi.org/10.1109/CVPR.2016.90
        arXiv:1706.03762
        """
        doi_records = parse_references(doi_list)
        self.assertEqual(len(doi_records), 3)
        self.assertTrue(all(r.is_doi_only for r in doi_records))
        self.assertEqual(doi_records[0].doi, "10.1038/nature14539")
        self.assertEqual(doi_records[1].doi, "10.1109/CVPR.2016.90")
        self.assertEqual(doi_records[2].doi, "10.48550/arXiv.1706.03762")

        text_refs = """
        # References
        [1] Vaswani, A., Shazeer, N. (2017). Attention Is All You Need. Advances in Neural Information Processing Systems.
        [2] Kaiming He, Xiangyu Zhang. 2016. Deep Residual Learning for Image Recognition. In CVPR.
        """
        txt_records = parse_references(text_refs)
        self.assertEqual(len(txt_records), 2)
        self.assertEqual(txt_records[0].title, "Attention Is All You Need")
        self.assertEqual(txt_records[0].year, "2017")
        self.assertEqual(txt_records[0].first_author_surname, "vaswani")
        self.assertEqual(txt_records[1].title, "Deep Residual Learning for Image Recognition")
        self.assertEqual(txt_records[1].first_author_surname, "he")


class TestCiteAuditVerification(unittest.TestCase):
    def setUp(self) -> None:
        self.fetcher = make_mock_registry_fetcher()

    def test_verified_crossref_and_openalex_matches(self) -> None:
        bib = """
        @article{lecun2015,
          title = {Deep learning},
          author = {LeCun, Yann and Bengio, Yoshua and Hinton, Geoffrey},
          journal = {Nature},
          year = {2015},
          doi = {10.1038/nature14539}
        }
        @inproceedings{vaswani2017,
          title = {Attention Is All You Need},
          author = {Vaswani, Ashish and Shazeer, Noam},
          booktitle = {NeurIPS},
          year = {2017}
        }
        """
        records = parse_references(bib)
        results = audit_bibliography(records, fetcher=self.fetcher, workers=2)
        self.assertEqual(len(results), 2)
        self.assertEqual(results[0].status, "VERIFIED")
        self.assertEqual(results[0].issues, [])
        self.assertEqual(results[1].status, "VERIFIED")
        self.assertEqual(results[1].matched.source, "OpenAlex")

    def test_catches_ai_hallucinated_fake_dois_and_hijacked_dois(self) -> None:
        bib = """
        @article{llm_fake_2024,
          title = {Autonomous Quantum Prompt Engineering in Tort Litigation},
          author = {hallucinated, Jonathan and Doe, Jane},
          journal = {Nature Legal Intelligence},
          year = {2024},
          doi = {10.1038/s41586-024-99999-z}
        }
        @article{llm_hijacked_doi,
          title = {Self-Evolving Transformer Compilers for Zero-Shot Jurisprudence},
          author = {Anderson, Mark},
          journal = {Nature},
          year = {2023},
          doi = {10.1038/nature14539}
        }
        """
        records = parse_references(bib)
        results = audit_bibliography(records, fetcher=self.fetcher, workers=1)

        self.assertEqual(results[0].status, "HALLUCINATED")
        self.assertTrue(any("Unresolvable DOI" in msg for msg in results[0].issues))

        self.assertEqual(results[1].status, "HALLUCINATED")
        self.assertTrue(any("DOI hijack" in msg for msg in results[1].issues))

    def test_catches_year_author_and_doi_mismatches_on_real_papers(self) -> None:
        bib = """
        @inproceedings{resnet_wrong_meta,
          title = {Deep Residual Learning for Image Recognition},
          author = {Johnson, Michael and Zhang, Xiangyu},
          booktitle = {CVPR},
          year = {2019},
          doi = {10.1109/CVPR.2019.99999}
        }
        """
        records = parse_references(bib)
        results = audit_bibliography(records, fetcher=self.fetcher, workers=1)
        self.assertEqual(len(results), 1)
        res = results[0]
        self.assertEqual(res.status, "MISMATCH")
        joined = " | ".join(res.issues)
        self.assertIn("Year mismatch: cited 2019, registry records 2016", joined)
        self.assertIn("First-author mismatch", joined)
        self.assertIn("DOI mismatch", joined)
        self.assertIn("10.1109/CVPR.2016.90", res.canonical_bibtex)

    def test_catches_retraction_warnings_from_crossref_and_openalex(self) -> None:
        bib = """
        @article{dias2021,
          title = {miraculous room-temperature ambient superconductor},
          author = {Dias, Ranga},
          year = {2021},
          doi = {10.1016/j.retracted.2021.001}
        }
        @article{rostova2020,
          title = {clinical efficacy of synthetic compound xz-40},
          author = {Rostova, Elena},
          year = {2020},
          doi = {10.1000/oa-retracted-99}
        }
        """
        records = parse_references(bib)
        results = audit_bibliography(records, fetcher=self.fetcher, workers=2)
        self.assertEqual(results[0].status, "RETRACTED")
        self.assertTrue(results[0].retracted)
        self.assertEqual(results[1].status, "RETRACTED")
        self.assertTrue(results[1].retracted)

    def test_offline_syntax_and_doi_precheck_mode(self) -> None:
        ok, _ = is_valid_doi_syntax("10.1038/nature14539")
        self.assertTrue(ok)
        bad_ok, reason = is_valid_doi_syntax("10.xxxx/fake-llm-doi")
        self.assertFalse(bad_ok)
        self.assertIn("Placeholder", reason)

        bib = """
        @article{clean_offline,
          title = {Deep Learning},
          author = {LeCun, Yann and Bengio, Yoshua},
          year = {2015},
          doi = {10.1038/nature14539}
        }
        @article{llm_etal_warn,
          title = {Some Plausible Survey Paper},
          author = {Smith, John et al.},
          year = {2023}
        }
        @article{broken_doi,
          title = {Fabricated Entry},
          author = {Doe, Jane},
          year = {2099},
          doi = {10.1234/placeholder}
        }
        """
        records = parse_references(bib)
        results = audit_bibliography(records, offline=True)
        self.assertEqual(results[0].status, "OFFLINE_OK")
        self.assertEqual(results[1].status, "OFFLINE_WARN")
        self.assertTrue(any("et al." in m for m in results[1].issues))
        self.assertEqual(results[2].status, "OFFLINE_INVALID")

    def test_urllib_http_fetcher_with_mocked_urlopen(self) -> None:
        class FakeHTTPResponse:
            status = 200

            def __init__(self, body: bytes) -> None:
                self._body = body

            def read(self) -> bytes:
                return self._body

            def __enter__(self) -> "FakeHTTPResponse":
                return self

            def __exit__(self, *args: Any) -> None:
                return None

        payload = json.dumps({"status": "ok", "message": {"DOI": "10.1038/nature14539"}}).encode("utf-8")
        with patch("urllib.request.urlopen", return_value=FakeHTTPResponse(payload)) as mocked_open:
            http_fetcher = make_default_http_fetcher(mailto="lab@example.edu")
            first = http_fetcher("https://api.crossref.org/works/10.1038%2Fnature14539")
            second = http_fetcher("https://api.crossref.org/works/10.1038%2Fnature14539")
            self.assertEqual(first["message"]["DOI"], "10.1038/nature14539")
            self.assertEqual(first, second)
            # In-memory cache prevents duplicate HTTP call
            self.assertEqual(mocked_open.call_count, 1)

        http_404 = urllib.error.HTTPError(
            url="https://api.crossref.org/works/10.1038%2Fmissing",
            code=404,
            msg="Not Found",
            hdrs=None,  # type: ignore[arg-type]
            fp=None,
        )
        with patch("urllib.request.urlopen", side_effect=http_404):
            http_fetcher_404 = make_default_http_fetcher()
            self.assertIsNone(http_fetcher_404("https://api.crossref.org/works/10.1038%2Fmissing"))

    def test_cli_formats_table_json_markdown_and_exit_codes(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            bib_path = Path(tmp) / "refs.bib"
            bib_path.write_text(
                """
                @article{lecun2015,
                  title = {Deep learning},
                  author = {LeCun, Yann and Bengio, Yoshua and Hinton, Geoffrey},
                  year = {2015},
                  doi = {10.1038/nature14539}
                }
                """,
                encoding="utf-8",
            )

            buf_json = io.StringIO()
            with redirect_stdout(buf_json):
                code = main([str(bib_path), "--format", "json"], fetcher=self.fetcher)
            self.assertEqual(code, 0)
            parsed = json.loads(buf_json.getvalue())
            self.assertEqual(parsed["summary"]["verified"], 1)

            buf_md = io.StringIO()
            with redirect_stdout(buf_md):
                code_md = main(
                    ["--text", "10.1038/nature14539\n10.1038/fake-hallucinated-999", "--format", "markdown"],
                    fetcher=self.fetcher,
                )
            # Non-zero exit code when hallucination is detected
            self.assertEqual(code_md, 1)
            self.assertIn("# CiteAudit Bibliography Verification Report", buf_md.getvalue())
            self.assertIn("https://iloara.com/citeaudit", buf_md.getvalue())

            buf_tbl = io.StringIO()
            with redirect_stdout(buf_tbl):
                code_off = main([str(bib_path), "--offline", "--format", "table"])
            self.assertEqual(code_off, 0)
            self.assertIn("OFFLINE_OK", buf_tbl.getvalue())

            report_str = format_audit_report([], output_format="table")
            self.assertIn("0 audited", report_str)


if __name__ == "__main__":
    unittest.main()
