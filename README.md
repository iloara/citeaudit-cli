# citeaudit-cli

> **Prefer a zero-install browser interactive auditor?** Paste your `.bib` file or Word/LaTeX reference list directly at **[https://iloara.com/citeaudit](https://iloara.com/citeaudit)** — instant visual verification, one-click corrected BibTeX / APA / GB/T 7714 export, and strict offline HTML audit reports by **[iloara](https://iloara.com)**.

A zero-dependency Python 3.9+ CLI and library that audits BibTeX (`.bib`), plain-text bibliographies, and raw DOI lists against official **CrossRef** and **OpenAlex** REST APIs to catch AI-fabricated citations, hijacked DOIs, retracted papers, and author/year mismatches before peer review.

---

## Catching AI-Fabricated Literature Review Citations in 3 Seconds

Large language models routinely fabricate plausible-looking citations — or worse, attach a real *Nature* or *CVPR* DOI onto an invented paper title.

Suppose `related_work.bib` contains four references drafted with AI assistance:

```bibtex
@article{lecun2015deep,
  title   = {Deep learning},
  author  = {LeCun, Yann and Bengio, Yoshua and Hinton, Geoffrey},
  journal = {Nature},
  year    = {2015},
  doi     = {10.1038/nature14539}
}

@article{smith2024hijacked,
  title   = {Self-Evolving Transformer Compilers for Zero-Shot Jurisprudence},
  author  = {Smith, Jonathan and Doe, Alice},
  journal = {Nature},
  year    = {2024},
  doi     = {10.1038/nature14539}
}

@inproceedings{resnet_wrong_year,
  title     = {Deep Residual Learning for Image Recognition},
  author    = {Johnson, Michael and Zhang, Xiangyu},
  booktitle = {CVPR},
  year      = {2019}
}

@article{dias2021retracted,
  title   = {Room-temperature superconductivity in a carbonaceous sulfur hydride},
  author  = {Snider, Elliot and Dasenbrock-Gammon, Nathan and Dias, Ranga P.},
  journal = {Nature},
  year    = {2020},
  doi     = {10.1038/s41586-020-2801-z}
}
```

Run `citeaudit`:

```bash
citeaudit related_work.bib
```

Output:

```text
----------------------------------------------------------------------------------------------
#    STATUS          KEY                  SIM%  CITATION & FINDINGS
----------------------------------------------------------------------------------------------
1    VERIFIED        lecun2015deep       100.0%  Deep learning
                                                doi:10.1038/nature14539 (2015, CrossRef (DOI))
2    HALLUCINATED    smith2024hijacked    14.8%  Self-Evolving Transformer Compilers for Ze...
                                                ! DOI hijack / fabricated title: DOI '10.1038/nature14539' actually resolves to 'Deep learning' (2015), and no work matching 'Self-Evolving Transformer Compilers for Zero-Shot Jurisprudence' exists in CrossRef or OpenAlex.
3    MISMATCH        resnet_wrong_year   100.0%  Deep Residual Learning for Image Recognition
                                                ! Year mismatch: cited 2019, registry records 2016.
                                                ! First-author mismatch: cited 'johnson', registry records 'He, Kaiming'.
4    RETRACTED       dias2021retracted   100.0%  Room-temperature superconductivity in a ca...
                                                ! RETRACTED WORK: 'Room-temperature superconductivity in a carbonaceous sulfur hydride' (10.1038/s41586-020-2801-z) is flagged as retracted.
----------------------------------------------------------------------------------------------
Summary: 4 audited | 1 VERIFIED | 1 MISMATCH | 1 RETRACTED | 1 HALLUCINATED
----------------------------------------------------------------------------------------------
```

`citeaudit` exits with code `1` whenever a `HALLUCINATED` or `RETRACTED` entry is detected (and on `MISMATCH` when `--strict` is set), making it drop-in ready for Overleaf/GitHub Actions pre-submission CI checks.

---

## Installation

Uses **only the Python 3.9+ standard library** (`pipx` or `pip` installs cleanly into any environment without version conflicts):

```bash
pipx install citeaudit-cli
# or
pip install citeaudit-cli
```

Run directly from a local checkout without installing anything:

```bash
python3 -m citeaudit.cli paper.bib
```

---

## Supported Inputs & Audit Modes

### 1. BibTeX (`.bib`), Plain-Text Bibliographies, and Raw DOI Lists

```bash
# Audit a LaTeX BibTeX bibliography
citeaudit references.bib

# Audit a plain-text reference list (APA, IEEE, Vancouver, MLA, GB/T 7714)
citeaudit manuscript_refs.txt

# Audit a newline-separated list of DOIs or arXiv IDs
citeaudit dois.txt

# Audit a single reference inline
citeaudit --text "10.1038/nature14539"
```

### 2. Output Formats (`--format table|json|markdown`)

```bash
# Markdown report with collapsible corrected BibTeX block (great for GitHub PR comments)
citeaudit references.bib --format markdown -o audit-report.md

# Machine-readable JSON for CI pipelines and manuscript workflows
citeaudit references.bib --format json -o audit.json
```

### 3. Air-Gapped / Instant Pre-Check (`--offline`)

Validate DOI syntax, catch LLM placeholder DOIs (`10.xxxx/...`, `10.1234/...`), detect broken BibTeX `author = {Smith et al.}` fields, and flag duplicate entries with zero network traffic:

```bash
citeaudit references.bib --offline
```

---

## What Each Status Means

| Status | Exit Code | Meaning |
| :--- | :--- | :--- |
| `VERIFIED` | `0` | Publication exists in CrossRef/OpenAlex; title, publication year, first author, and DOI match; not retracted. |
| `MISMATCH` | `0` (`1` with `--strict`) | Real publication matched (`>= 82%` title similarity), but cited year, first author, DOI, or duplicate entry has discrepancies. Includes canonical BibTeX fix. |
| `RETRACTED` | `1` | Matched work is flagged as retracted or withdrawn in CrossRef (`update-to` / `is-retracted-by`) or OpenAlex (`is_retracted`). |
| `HALLUCINATED` | `1` | DOI does not resolve, DOI belongs to an unrelated paper (DOI hijack), or neither CrossRef nor OpenAlex indexes any matching title. |
| `OFFLINE_OK` / `OFFLINE_WARN` / `OFFLINE_INVALID` | `0` / `0` (`1` with `--strict`) / `1` | Offline syntax, BibTeX completeness, and DOI format pre-check verdicts (`--offline`). |

---

## CLI Options

```text
citeaudit [input] [options]

  input                        Path to .bib, plain-text references, or DOI list ("-" for stdin)
  --text TEXT                  Audit raw bibliography text or DOI passed directly via CLI
  --offline                    Run 100% offline syntax, BibTeX anomaly & DOI format pre-check
  --format {table,json,markdown}
                               Output report format (default: table)
  -o, --output FILE            Write report to FILE instead of stdout
  --workers N                  Concurrent CrossRef/OpenAlex lookup threads (default: 4)
  --mailto EMAIL               Contact email for CrossRef/OpenAlex polite pool header
  --strict                     Exit with code 1 on MISMATCH / OFFLINE_WARN as well
  --exit-zero                  Always exit with code 0 after writing report
  -V, --version                Show version
```

---

## 中文速查（科研 / 硕博毕业论文参考文献防幻觉核查）

针对毕业论文盲审、SCI/CCF 投稿与文献综述中常见的 **大模型虚构假文献、张冠李戴假 DOI、年份/第一作者偏差及撤稿文献误引**，`citeaudit` 仅用 Python 标准库即可直连 **CrossRef + OpenAlex** 两大全球权威学术索引逐条核验：

- **不想配命令行？直接打开免安装网页版交互式核查台**：**[https://iloara.com/citeaudit](https://iloara.com/citeaudit)**（粘贴 `.bib`、Word 参考文献或 GB/T 7714 列表即刻查验，支持一键复制修正后的 BibTeX / GB/T 7714 / APA 引用）。

```bash
# 1. 核查 LaTeX BibTeX 文献库（自动识别假 DOI、撤稿预警与作者/年份偏差）
citeaudit thesis.bib

# 2. 核查纯文本参考文献（支持 GB/T 7714 `[J]`/`[C]`、APA、IEEE 编号格式及纯 DOI 列表）
citeaudit refs.txt --format markdown -o 文献体检报告.md

# 3. 纯离线语法与占位假 DOI 预检（零联网，秒级排查 `author={... et al.}` 与 `10.xxxx/` 等典型 AI 残留）
citeaudit thesis.bib --offline
```

---

## License

[MIT](./LICENSE) © 2026 [iloara](https://iloara.com)

> **Non-CLI & team workflow:** Audit bibliographies directly in your browser with **[CiteAudit Web](https://iloara.com/citeaudit)**.
