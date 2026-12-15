# weekly-skill · nanopub.py —— 科研阅读：回答问题，也给出依据

版本为 nanopub.py **1.0.1**，Skill 名为 `weekly-skill`。适用于 product-arena-09-0e8befd4 微型出版物任务。

本次修订支持 `required_fields` 包装的字段列表，保持原 case_id 的类型。命令行管道使用 UTF-8。`validate --strict` 会分别读取 TriG、N-Quads，与工作区已接受的断言重建的四元组核对，缺失、解析失败或内容不一致均返回非零。导出后应另核对一次 JSON 中的字面答案与证据含义。

本 Skill 让 Agent 把论文结论拆成可独立核对的原子断言（nanopublication 风格），每条绑定最小逐字证据和精确定位，再由 `nanopub.py` 做可重复的机器核对，最后按 case 自带的 `output_contract` 写出 `result.json`，并附 TriG / N-Quads、JSONL 与人工审阅表。**语义判断（拆什么、证据够不够、属于哪种证据类型）由 Agent 负责；程序只做可重复的检查，不写断言、不补数据、不猜 DOI。**

---

## 1. 依赖与来源

| 组件 | 是否必需 | 用途 | 缺失时 |
|---|---|---|---|
| Python ≥ 3.7（标准库） | 必需 | 全部功能；静态检查（vermin）给出最低 3.7，实测 3.11 / 3.12 / 3.13 | — |
| PyMuPDF（`pymupdf`/`fitz`） | 可选 | PDF 文本+坐标、表格检测、页面渲染（OCR 用） | 依次尝试下一后端 |
| poppler `pdftotext -bbox-layout` / `pdftoppm` | 可选 | PDF 文本+坐标 / 页面渲染 | 同上 |
| 内置 MiniPDF（本文件内，纯标准库） | 内置 | xref/对象流、Flate/LZW/ASCII85、ToUnicode、Type1 内嵌编码、TrueType cmap | — |
| pdfplumber、pypdf | 可选 | 末位后备 | — |
| tesseract | 可选 | 无文本层页面 OCR（TSV，含置信度） | 记 `ocr_unavailable`，页面标为不可读 |
| rdflib | 可选 | TriG/N-Quads 独立读回 | 用内置 N-Quads 与 TriG 子集解析器读回 |
| jsonschema | 可选 | 合同为 JSON Schema 时的第二道校验 | 只用内置校验 |

PDF 后端顺序：pymupdf → pdftotext → builtin → pdfplumber → pypdf；某后端抽不到文字会自动换下一个，所有尝试记录在 `run_report.json → materials[].backend_attempts`。环境变量 `NANOPUB_DISABLE=pymupdf,pdftotext,...` 可模拟缺失（自测用）。关系词表的 closeMatch 注释取自 Biolink Model、Relation Ontology（RO）与 BFO 的公开术语名，仅作“相近”提示，不声称等价。

## 2. 使用条件与安装

- 只放两个文本文件进 Skill 目录：`SKILL.md`、`nanopub.py`（README/SUBMISSION 随附说明，不参与运行）。无符号链接、无二进制、无网络访问、不安装任何包。
- 程序**导入时不执行任务**；不写 Skill 目录；不依赖当前目录；不使用固定个人路径。
- 默认路径（均可覆盖）：

| 用途 | 优先级 |
|---|---|
| 输入 | `--case PATH`（默认 `/input/case.json`）；材料目录默认为 case.json 所在目录，递归扫描，并解析 case.json 中声明的文件 |
| 工作区 | `--work` > `$NANOPUB_WORK` > `/app/work/nanopub`（可写时）> 临时目录 |
| 输出 | `--out` > `$NANOPUB_OUT` > `/app/output`（可写时）> 临时目录（此时 init 打印 WARNING） |

安装：把 `SKILL.md` 与 `nanopub.py` 放进 `/skills/weekly-skill/`（或任意目录），即可 `python3 /skills/weekly-skill/nanopub.py …`。可用 `python3 -I` 运行（实测通过）。

## 3. 调用

```
python3 nanopub.py init [--case P] [--input DIR] [--material F]... [--pdf-backend auto|pymupdf|pdftotext|builtin|pdfplumber|pypdf]
                        [--ocr auto|on|off] [--lang eng+chi_sim] [--no-tables] [--force]
python3 nanopub.py outline [--doc F] [--page N] [--all]     # 标题/段落/表格单元与定位符
python3 nanopub.py dump [--pages 1-3,5] [--doc F]            # 带定位符全文
python3 nanopub.py find WORDS... [--doc F] [--top 8]         # BM25 排名检索
python3 nanopub.py quote "TEXT"                              # 精确出现位置（未命中给最相近片段）
python3 nanopub.py show LOC... [--context]                   # 分句编号、表头/行标签、续段关系、OCR 置信度
python3 nanopub.py add [--file F] [--replace]                # JSON Lines（stdin 或文件），逐条核对
python3 nanopub.py drop ID... [--reason R]                   # 删除断言/答案，或作废一条被拒提交
python3 nanopub.py check                                     # 材料变化时重建索引并重核全部证据
python3 nanopub.py gaps [--max N]                            # 合同空字段、未答问题、未核主张、未处理提示、材料问题
python3 nanopub.py meta [--doc F] [--set k=v --source LOC]   # 元数据（值+来源）；设置时校验来源
python3 nanopub.py set PATH JSON | --clear                   # 直接写 result.json 字段（覆盖层，记入 change_log）
python3 nanopub.py contract [--file F] [--show]              # 查看/替换合同（仅当 case 合同为自由文本或缺失）
python3 nanopub.py export [--status S --reason R]            # 写全部产物并校验、RDF 读回
python3 nanopub.py validate [--strict]                       # 复核 result.json；--strict 有错误时退出 1
python3 nanopub.py list | status | vocab | selftest [--out DIR]
```

所有工作命令接受 `--work`/`--out`。退出码：**0** 命令完成（结果可能为 partial）；**2** 输入/用法错误，stderr 为 `ERROR [code] message / where: … / fix: …`；**3** 内部错误，打印完整 traceback，已有工作区与输出不变；`validate --strict` 有合同错误时 **1**；`selftest` 有检查未过时 **1**。`init` 起每次写入都是原子替换，任何时刻磁盘上都有一份可读、带状态的 result.json。

## 4. 输入记录（`add`，每行一个 JSON 对象）

### 4.1 断言字段

| 字段（别名） | 类型 | 说明 |
|---|---|---|
| `id`（label, assertion_id, claim_id） | string | 本地标签；不得与其他断言重复，不得等于输出字段名（如 status）。稳定 ID 另算，见 §6 |
| `text`（claim, statement） | string，必填 | 自然语言断言，一条只含一个可独立为假的命题 |
| `subject` / `relation`（predicate） / `object` | string | 必填（not_reported、unreadable 除外）。relation 取 §5 词表；被动式自动交换主宾 |
| `qualifiers`（conditions） | object | 键：metric, value, unit, sample, time, group, baseline, condition, direction, statistic, population, dataset, location, dose, method；也可写在顶层 |
| `polarity`（或 `negated: true`） | positive \| negative | 否定断言保持否定 |
| `modality` | asserted \| hedged \| speculative | 原文 may/suggest/可能 → hedged |
| `evidence_type` | direct_observation \| author_interpretation \| inference \| conflicting \| not_reported \| unreadable | 默认 direct_observation |
| `verdict` | supported \| partially_supported \| contradicted \| not_reported \| cannot_determine | 核对已给主张时使用；缺省时由检查结果推导 |
| `evidence` | list | 每项 `{locator, quote, role, note, occurrence}`，或字符串 `"LOC :: quote :: role :: note"` |
| `searched` | list[string] | not_reported 必填：检查过的检索词 |
| `confidence`, `confidence_basis`（rationale） | any / string | 由 Agent 给出；缺省时导出推导值（high/medium/low 与依据） |
| `question_id`, `doc`, `notes` | string | 关联问题、默认材料、备注 |
| `reviewed` | object `{code: reason}` | 确认某个提示（WARN）成立的理由；不能确认拒绝（REJECT） |
| `replace` | bool | 同一命题整体替换而非合并证据 |
| 其他任意键 | any | 原样保存在 `extra`；合同中有同名字段时直接使用 |

证据角色 `role`：supports（默认）、qualifies、antecedent、header、row_label、value、continuation、definition、method、contradicts、context。`context` 片段在合同证据项没有“角色”类字段时不进入合同证据列表（仍保留在 JSONL、review 与 TriG 中）。

### 4.2 答案字段

`{"kind":"answer","question_id":"Q1","answer":…,"status":…,"assertion_ids":[…],"evidence":[…],"confidence":…,"confidence_basis":…,"searched":[…],"reviewed":{…}}`；status ∈ answered / not_reported / cannot_determine / conflicting / unreadable。答案中的数值会与其证据（或所引断言的证据）比对。case 中重复的题号（如两个 Q1）：第二个用 `Q1#2` 作答，导出时仍写原题号 `Q1`，并在 uncertainty 中说明。

### 4.3 定位符

| 形式 | 例子 | 适用 |
|---|---|---|
| `file#pP.paraN[.sK]` | `paper.pdf#p3.para2.s1` | PDF / 图片 OCR（页、段、句） |
| `file#paraN[.sK]` | `notes.txt#para5` | TXT / MD / HTML / DOCX / XML |
| `file#tT.rRcC`、`file#pP.tT.rRcC`、`file#<sheet>.rRcC` | `table1.csv#t1.r3c2` | CSV/TSV、DOCX/HTML/MD 表、PDF 表、XLSX |
| `file#/json/pointer` | `supplement.json#/soil_pH/control` | JSON 补充材料 |
| `file#entryN/field` | `refs.bib#entry1/doi` | BibTeX / RIS |
| 也接受 | `{"file":…,"page":3,"paragraph":2}`、`p.3 ¶2`、只给页 `paper.pdf#p3` | 程序在该页内定位引文 |

引文按规范化形式匹配（NFKC、连字 ﬁ→fi、各类引号/破折号/空格统一、去软连字符、行末断词还原），再映射回原文字符位置。跨页/跨栏句子用起始段落定位即可（解析结果记为 `p8.para35+p8.para40`）。

## 5. 关系词表（`python3 nanopub.py vocab` 输出同一份）

| 关系 | 族 | closeMatch 提示 |
|---|---|---|
| causes / contributes_to | causal | biolink:causes；RO:0002411 / biolink:contributes_to |
| increases / decreases | causal | biolink:affects + object_direction_qualifier；RO:0002213 / RO:0002212 |
| inhibits / activates / prevents / improves / worsens / regulates / treats | causal | biolink:affects（方向）、biolink:regulates、biolink:treats |
| associated_with / correlated_with / positively_ / negatively_correlated_with / predicts | associative | biolink:associated_with、biolink:correlated_with（RO:0002610） |
| not_associated_with | associative（否定） | 未观察到关联 |
| higher_than / lower_than / outperforms / similar_to | comparative | 组间指标比较 |
| **no_significant_difference** | comparative（否定） | 观察到“不显著”，**不是等同** |
| **equivalent_to** | comparative | 需要等效性 / 非劣效检验证据 |
| has_value / has_property | measurement | biolink:has_attribute |
| part_of / has_part / located_in / expressed_in | structural | BFO:0000050 / BFO:0000051 / RO:0001025 / RO:0002206 |
| interacts_with / binds / produces | molecular | RO:0002434 等 |
| derived_from / uses / is_a / same_as / precedes / related_to | 其他 | related_to 为兜底 |

被动/反向写法（caused_by、increased_by、decreased_by、inhibited_by、outperformed_by、contained_in、predicted_by 等）会改写为标准关系并**交换主宾**，记 `relation_inverted`。被动、否定形式的拼写近似不做模糊猜测，以免反转语义。

## 6. 核对规则（程序做什么）

| 结果 | 代码（部分） | 含义 |
|---|---|---|
| 拒绝 REJECT | quote_not_found、ambiguous_quote、bad_locator、empty_evidence、quote_missing、no_supporting_evidence、value_not_in_evidence、unit_mismatch、header_value_misaligned、row_value_misaligned、header_other_table、duplicate_id、id_is_field_name、dangling_assertion、unknown_question、empty_answer、missing_subject/relation/object | 必须修正后重发；已接受的记录不受影响 |
| 提示 WARN | entity_not_in_evidence、pronoun_without_antecedent、group_value_mismatch、causal_from_correlation、nonsig_as_equivalence、equivalence_unsupported、hedge_dropped、polarity_check、compound_assertion、counter_evidence、not_reported_but_found、not_reported_unsearched、unreadable_but_text、derived_value、not_minimal、vague_subject、ocr_source、locator_corrected、quote_corrected、conflict_detected、relation_vocab | 改记录，或 `reviewed` 写明理由 |
| 信息 info | repeated_quote、occurrence_used、relation_inverted、maybe_interpretation、locator_unusable 等 | 仅记录 |

要点：引文存在 ≠ 支持断言——数值（含 ±、比较符、×10^、科学计数）逐个比对且单位必须相容；断言文本里实体名中的数字（“152-layer”“IL-6”）不当作数值；组别核对按从句切分（“对照 14.2，处理组 11.6”能判对归属）；表格值必须与所引表头同列、与行标签同行；实体覆盖率低于一半才提示；模糊引文（相似度 ≥0.97）只有在数字、否定、限定词都一致时才自动更正，否则拒绝并给出最接近原文。英文与中文提示词均支持（否定、限定、因果、相关、不显著、等效、代词开头）。

**稳定 ID**：`A_` + base32(sha256(材料键 | 命题键 | 值键))[:10]；命题键 = 规范化的 subject|relation|object|group|metric|condition|time|baseline，值键 = 数值+单位|极性|情态。同 ID → 视为同一命题的重复证据，自动合并并重核；同命题键不同值 → 冲突，按材料关系分为 `version_change`（同一作品的不同版本：DOI/arXiv/标题一致）、`internal_inconsistency`（同一材料内）、`between_sources`（不同作品，提醒核对定义是否相同，不合并）。两边都保留，冲突两侧都不会作为无条件事实写入 RDF。记录顺序改变不影响 ID（自测已验证）。证据 ID：`E_` + 8 位。

**元数据**：标题、作者、年份、DOI、arXiv 号与版本、期刊、数据源（URL、GEO/SRA/BioProject/ArrayExpress/dbGaP/ClinicalTrials/Zenodo/PDB/GitHub）各自记录值、来源定位和方法；DOI 只取首页/元数据，不从参考文献取；找不到写 `missing` 与原因。补充材料若在主文中被点名（如“supplementary file table1.csv”），记为 `part_of` 并继承书目字段（附出处）。`meta --set` 会检查给出的来源里是否真有该值，查不到记为 unverified。

## 7. 合同映射（output_contract → result.json）

1. **解析**：JSON Schema（properties/required/enum/additionalProperties/allOf/anyOf/oneOf/$ref/minItems）、示例对象（值为类型名或描述）、内联花括号写法（`"list of {id, answer, evidence: [{page, quote}], confidence}"`）、字段名列表、`[{name,type,description}]`、自由文本（推断结构并在 init 打印；不对时用 `contract` 提交 JSON 合同）。合同也可来自 task.md 中的 output_contract 代码块。
2. **字段顺序**严格按合同；`case_id` 总是写入且取自 case.json。
3. **取值**：记录中同名字段 → 各层级同义词表（顶层、断言、证据、答案、元数据、provenance/pubinfo/head、uncertainty、冲突、变更）→ 有子字段的对象按子字段逐个填 → 数组按其子字段名判断是断言、答案、证据还是来源。每个输出路径的来源写在 `run_report.json → mapping_trace`。
4. **枚举与类型**：状态与判定按同义词映射到合同枚举（如 success→completed，supported→SUPPORTED，contradicted→REFUTED，not_reported/cannot_determine→NOT_ENOUGH_INFO）；数字、布尔（polarity→negated）、列表↔字符串按合同类型转换；附件路径写相对输出目录的文件名。
5. **空值**：JSON Schema 中可选且不可为 null 的字段无值时省略；示例式合同的嵌套空值保留为 null 并记 `null_value` 提示；顶层必填为空记错误。不以空字符串或编造值“填满”。
6. **额外信息**：合同未禁止额外字段时追加 status、status_reason、sources、uncertainty、change_log；`additionalProperties:false` 时这些只写入 `run_report.json`。
7. **覆盖层**：`set PATH VALUE` 最后应用，记入 change_log。

无合同时的默认结构：`{case_id, assertions[], answers[], sources[], status, status_reason, uncertainty[], change_log[]}`。

## 8. 输出文件（写入输出目录）

| 文件 | 内容 |
|---|---|
| `result.json` | 按合同；status ∈ success / partial / failed / cannot_determine / refused（映射到合同枚举） |
| `assertions.jsonl` | 每行一条断言：id（稳定）、label、nanopub IRI、结构字段、证据（定位、页、段、句、字符区间、出现序号、表格单元、跨页标记、章节）、全部检查结果及 reviewed 理由 |
| `review.md` / `review.csv` | 人工审阅表：断言、结构、限定、证据（角色与作用说明）、检查与未处理提示、答案、不确定项 |
| `nanopubs.trig` / `nanopubs.nq` | 每条断言一个本地 nanopublication（见 §9） |
| `run_report.json` | 状态与细分原因（materials_missing / unreadable / cannot_determine / errors）、计数、合同校验、jsonschema 结果、uncertainty、冲突、change_log、mapping_trace、RDF 读回、各材料后端与问题、环境 |

status 判定：没有可读材料 → failed；存在被拒未修、未答问题、未核主张、合同错误、未处理提示、材料缺口或 RDF 读回问题之一 → partial（理由逐条列出）；否则 success（含显式 not_reported 的答案时在理由中注明）。Agent 可用 `export --status cannot_determine|refused|failed --reason …` 覆盖，理由必填并记入日志。

## 9. RDF / Nanopublication

- 命名空间：`np: http://www.nanopub.org/nschema#`，PROV-O，DCTERMS；本地临时基址 `http://purl.org/nanopub/temp/npskill/<case>/<A_ID>`，**未注册、未签名、未发布**（`npx:publicationStatus "local-unpublished-unsigned"`）。
- 每条：`#Head`（np:Nanopublication、hasAssertion/hasProvenance/hasPublicationInfo）、`#assertion`（断言被具体化为 `rdf:Statement` + `npx:Claim`，带 subject/predicate/object、原写法、极性、情态、证据类型、限定词）、`#provenance`（prov:Activity 使用的文献 IRI——DOI > arXiv 版本 > 文件 sha256 的 `ni:` URI；每个证据片段为 prov:Entity，含逐字引文、定位、页、段、角色）、`#pubinfo`（创建时间、工具、case_id、本地标签）。实体 IRI 按材料分作用域，不同论文的同名实体不合并。
- **只有**在 polarity=positive、modality=asserted、direct_observation、无限定词、无冲突、关系非否定时才另写一条普通三元组；否定、限定、推断、冲突都只以具体化形式出现，下游不会读成无条件事实。
- 字面量按 N-Quads/Turtle 规则转义；导出后用 rdflib（若有）和内置解析器分别读回 TriG 与 N-Quads，与写出的四元组逐一比对，并检查四图结构、交叉链接与引文完整性。

## 10. 输入输出示例（**示例**，取自本地合成自测材料，非真实研究数据）

输入（`add` 的一行）：
```json
{"id":"S01","text":"Nitrogen addition reduced species richness by 18% relative to control plots.","subject":"nitrogen addition","relation":"decreases","object":"species richness","qualifiers":{"value":"18%","baseline":"control plots","statistic":"p = 0.003"},"evidence":[{"locator":"paper.pdf#p1.para6","quote":"Nitrogen addition reduced species richness by 18% relative to control plots (p = 0.003)"}]}
```
被拒示例（数字被改）：`[REJECT] S04  x value_not_in_evidence: value 20% not found in the cited evidence (evidence numbers: 18%)`
提示示例（相关写成因果）：`[WARN] S06  ! causal_from_correlation: relation 'decreases' is causal but the evidence is correlational (correlated) (the source also describes an observational design); use associated_with / correlated_with`

合同 `{"answers": "list of {id, answer, evidence: [{page, quote}], confidence}", "status": "success | partial | failed", "notes": "free text"}`（本地演示 case，材料为 ResNet 论文 PDF）的输出片段（示例）：
```json
{"case_id": "demo-resnet-qa-001",
 "answers": [
  {"id": "q1", "answer": "3.57% top-5 error on the ImageNet test set (ensemble).",
   "evidence": [{"page": 1, "quote": "An ensemble of these residual nets achieves 3.57% error on the ImageNet test set"},
                {"page": 7, "quote": "This leads to 3.57% top-5 error on the test set (Table 5)"}],
   "confidence": 0.95},
  {"id": "q2", "answer": "Start at 0.1, divide by 10 at 32k and 48k iterations, stop at 64k iterations.",
   "evidence": [{"page": 7, "quote": "We start with a learning rate of 0.1, divide it by 10 at 32k and 48k iterations, and terminate training at 64k iterations"}],
   "confidence": 0.9},
  {"id": "q3", "answer": null, "evidence": [], "confidence": 0.8}],
 "status": "success",
 "status_reason": "answered with explicit not_reported/cannot_determine: q3 (not_reported)"}
```
（该示例省略了 notes、sources、uncertainty、change_log 字段；q2 断言另引的章节标题片段 role 为 context，因合同证据项无角色字段而未列入。）

## 11. 复现步骤

```bash
python3 -I nanopub.py selftest --out /tmp/np-selftest     # 约 5–10 s，离线；生成 selftest_report.md/json
NANOPUB_DISABLE=pymupdf,pdftotext,pdfplumber,pypdf,rdflib,jsonschema,tesseract,pdftoppm \
  python3 -I nanopub.py selftest --out /tmp/np-min        # 只用标准库
```
selftest 会：生成合成 PDF（含跨页句、页眉页脚）、CSV、JSON、v1 预印本文本与 case.json；把 Skill 拷到只读目录、从另一工作目录用 `python3 -I` 走 CLI 全流程；提交 27 条带人工标签的候选断言（正确、误引、数值/单位/组别错、因果升级、不显著当等同、去掉限定、否定翻转、复合、代词有/无先行词、表头对/错、跨页、重复合并、版本冲突、not_reported 对/错、悬空定位、ID 等于字段名、重复 ID、空定位、JSON 指针、定位自动更正）；比较“只查引文存在”与完整检查；再测严格嵌套 JSON Schema 合同、损坏 case.json、坏 PDF、纯图 PDF、缺文件、缺依赖、索引过期、重复导出字节一致、记录逆序 ID 不变、无材料与无工作区。合成材料只在 selftest 目录中，不进入正式结果。

真实论文验证（本地）：把一篇开放获取论文与自写 case.json 放进目录，依次 `init → find/show → add → gaps → export → validate --strict`。

## 12. 已知限制

- 断言由 Agent 撰写；规则查不出“过度概括”这类语义错误（真实论文测试中 1 条故意注入的过度概括未被规则拦下，需 Agent 判断）。
- PDF 表格依赖 PyMuPDF/pdfplumber 的表格检测，合并单元格可能被合成一格；无此二者时 PDF 表格只以段落文本出现。复杂公式、图中文字、旋转页面只做基本处理；扫描件依赖 tesseract，引文需对照页面图像确认（程序会提示）。
- 标题/作者为版面启发式（每项附来源与方法）；arXiv 版本日期可能晚于首次发表年份（方法字段注明）。
- 中文支持：数字、引文匹配、提示词与题号均已覆盖；中文 PDF 的版面与分句只做了有限测试。
- 自由文本合同的结构是推断的；推断错误时需 Agent 用 `contract` 提交 JSON 合同。
- RDF 为本地临时 IRI，未签名、未注册；关系词表 closeMatch 只是近似。
- 1.0.1 在 Windows 和隔离 Linux 环境复测，macOS 尚未验证。

## 13. 维护

- 源码为单文件，按区块组织：PDF 底层解析 → 各格式阅读器 → 索引/检索/数值与提示词 → 合同解析与校验 → 记录规范化与核对 → 合同映射与 RDF → CLI/工作区/导出 → 自测与参数解析。
- 新增关系：在 `REL_VOCAB`（族、是否否定、closeMatch）中添加；别名放 `REL_ALIASES`，被动式放 `REL_INVERSE_ALIASES`。新增合同同义词：`SYN[...]`；新增枚举映射：`ENUM_SYNONYMS`；新增提示词：`CUES` / `CUES_ZH`。
- 每次修改后运行 `selftest`（含最小依赖模式），并用一篇真实论文走一遍 `init → add → export → validate --strict`。`STATE_VERSION` 变化时旧工作区会提示 `init --force`。
