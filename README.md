# Claim Evidence · 可回查的微型出版物

版本 1.0.1 ｜ Python 3.10+ ｜ 离线运行 ｜ [问题反馈](https://github.com/handsometaozui/playground-claim-evidence-astra/issues)

从一个数值回到测量对象、条件、原句、物理页和论文版本。每条断言有独立的局部标识，带有未解决风险的草稿留在工作区。使用者可以只取 JSONL，也可以把每条记录的四个命名图放入 RDF 数据库。

## 十分钟内可复现的示例

下载整个目录，保留相对路径。在脚本目录运行下列命令，trial 必须是新目录。Windows 可用 python 代替 python3。

```bash
python3 example.py trial
python3 nano.py --base trial find 'Tile A' --around 1
python3 nano.py --base trial check
python3 nano.py vocab
```

example.py 包含 20 条中英文虚构示例和 13 个定向错误。它生成试验材料，按正常入口建立索引，提交正确批次及错误批次，再修复。可对照 trial/work 下的三份 revision 文件。正常阅读论文不会加载示例。查看结果用 trial/output/review.md。

**示例输入**。下列四行构成一个可以独立运行的最小案例。把它们保存到 study/input/paper.txt。

```text
Roof trial | Example Team | 2025 | v1
At noon Tile A reached 18 °C.
At noon Tile B reached 22 °C.
At night Tile A reached 12 °C.
```

将 `{"case_id":"roofs","output_contract":["case_id","assertions","status","evidence","uncertainty"]}` 保存到 study/input/case.json。把以下对象保存到 study/edit.json，所有文件使用 UTF-8。

```json
{
  "metadata":{"D1":{"title":"Roof trial","authors":["Example Team"],"year":2025,"version":"v1","refs":["D1.1"],"missing":"材料未给 DOI 和独立数据集编号"}},
  "claims":[{"id":"A1","subject":"Tile A","relation":"measures","object":"18 °C","metric":"temperature","scope":"noon","value":"18","unit":"°C","statement":"正午 Tile A 的温度为 18 °C。","refs":["D1.2"],"confidence":"high","why":"测量对象、时段和温度在同一行直接报告。"}],
  "coverage":{"正午甲板温度":["A1"]},
  "status":"success","change":"核对正午时段及单位"
}
```

```bash
python3 nano.py --base study scan
python3 nano.py --base study find 'noon'
python3 nano.py --base study put study/edit.json
python3 nano.py --base study check
```

**示例输出节选**。完整记录另含 URI、作者、四图名称、指纹与字符区间。

```json
{"id":"A1","subject":"Tile A","relation":"measures","object":"18 °C","scope":"noon","evidence":[{"block":"D1.2","location":"L2","quote":"At noon Tile A reached 18 °C."}]}
```

若再问“正午乙板比甲板高多少”，需要两条测量证据，计算过程写在 derivation，不能直接引用夜间读数。见 example.py 的 C20。C19 演示矛盾报告的处理方式。

## 工作流程与文件

平台使用 /input、/app/work 和 /app/output，不带 --base。Agent 读 SKILL.md，核对所需对象和数量，按原文拆分，再提交约束明确的 JSON 批次。脚本只在本机解析与核验，不调用模型服务。

| 资源 | 作用 |
|---|---|
| nano.py | scan 建索引，find 检索，page 渲染，put 增量修改，check 只读重算，vocab 输出关系词表 |
| source.py | 分栏、跨页检索所需的页与块定位、版面辅助行、按需 OCR 和文件指纹 |
| contract.py | 展开字段引用，解析字段列表和部分 JSON Schema。检查类型、枚举、必填、嵌套对象和数组 |
| graph.py | 关系字典、规范 JSON、局部标识、命名图及序列化 |
| example.py | 离线示例、配对故障测试与修复重放 |

索引和合同辅助模块沿用同一作者的 [Parallel Paper](https://github.com/handsometaozui/playground-parallel-paper-astra)。其余模块为本题编写。文件路径相对输入根。按路径排序分配 D1、D2 等文档号，块号为本次索引顺序。跨版本用文件指纹、页和引文复查，不能硬编码运行时块号。

每次 put 写整条断言，变更保存到 work/revision-*.json。重放应使用同样的原文、解析器、scan 参数及批次顺序。--reset 会清空项目状态和同名输出，保留历史时使用新目录。成功生成草稿不等于完成，检查输出状态及 audit。check 碰到硬错误、未核实的提示或导出不一致返回非零。最后如手工适配合同，另核对自定义字段，后续 put 会重建结果。

1.0.1 支持用 python3 -I 启动 nano.py。只读安装时，所有临时文件与案例结果仍在项目目录。scan 首次失败会尽量写入带原因的 unable 记录。page 失败时报告文件、物理页与读取原因，可继续读取其他材料。若安装目录变动或脚本依赖缺失，先运行 vocab 核查入口。

coverage 推荐写成问题到 ID 数组的映射，空数组或引用未导出的 ID 会导致检查失败。未报告项请给出有理由的 gap ID。旧版自由文本说明仅供阅读。引用单条记录优先使用 @id:A1。若原始断言 ID 正好为 claims，用 @id:claims 取该条，@claims 仍表示整个已导出断言列表。更新版本将改变内容标识，请连同原稿和版本归档导出文件。

## 字段字典

| 字段 | 含义和约定 |
|---|---|
| id、uri、graphs | 案例内稳定键、记录内容标识、head/assertion/provenance/pubinfo 的 URI。id 在修订中保持不变，内容改变会生成新 URI |
| statement、subject、relation、object | 可独立判断的命题及方向，四项均为非空字符串。可补 subject_uri、object_uri，限证实过的 HTTP(S) 或 URN。aliases 为原文中可查的主体别名数组 |
| scope、metric、value、unit、comparator、qualifiers | 条件与范围必填。其余按场景记录指标、值、单位、基线、区间和限定。保留原始数值精度，用字符串可保留尾随零 |
| polarity、modality | positive、negative、no_significant_difference、unclear。模态有 observed、possible、hypothesis、author_interpretation、definition、reported、uncertain、calculated |
| basis、derivation、uncertainty | direct 直接报告，inferred 记录推导，conflict 保留异议。not_reported、unsupported、unreadable、out_of_scope 为范围内缺口或排除项，单独输出 |
| confidence、why、review | high 为直接且清晰，medium 表示需要跨段解释或存在歧义，low 表示依据薄弱。why 为抽取置信依据，review 记录风险的具体人工复核。不能把统计显著性当成抽取可信度 |
| refs → evidence | 输入精确引文或块号。输出有 block、start/end、prefix、suffix、quote、来源页、位置与块指纹。start/end 为 NFC 归一化、折叠空白后的块内 Unicode 字符半开区间，从 0 起。page 从 1 起，bbox 为左上原点的点坐标 |
| role、locator、use | support 直接支撑，method 为方法，context 解释条件，counter 是冲突证据。locator 补图表行列，use 说明该片段的独立作用。exclusive_numbers 列出删掉此片后其他非反证片段无法覆盖的断言数字，仅辅助判断 |
| metadata → sources | 按 D 号写 title、authors 数组、year、version、identifier、dataset、refs、locator、missing。发表年与修订年分开。缺失保持空值，sha256 只标识本地文件 |
| links、coverage、gaps、limits | links 为其他断言 ID 数组。coverage 按问题、结论或章节列出处理过的 ID。gaps 保存有依据的未报告等记录。limits 为当前全部限制的字符串数组 |
| fields、change | 合同字段按键合并，@ 开头的完整占位字符串动态引用已导出对象。change 说明本轮修订理由，changes 记录批次和前后指纹 |

关系控制方向。measures 用于主体的某个指标取值，higher_than、lower_than、differs_from 用于主体指标相对客体，associated_with 与 predicts 不升级为 causes。uses、evaluated_on、requires、limited_by 描述方法或限制。没有合适关系时用 reports 并补 relation_label。去重比较主体、指标、范围、基线、关系、客体、极性、模态、值、单位和限定；相同条件下的测量与相对比较分开核查。别名同一性和跨论文实体消歧由人或 Agent 核对。

## 导出与独立复核

- result.json 保留 case_id 与原合同，nanopubs.jsonl 每行一个已导出对象。review.md 用于阅读，evidence.tsv 直查引文，audit.json 列出错误、提示、覆盖、排除、文件指纹与来源告警。
- nanopubs.trig、nanopubs.nq 表达同一 RDF 数据集，使用 [Nanopublication 结构](https://nanopub.net/guidelines/working_draft/) 和 [PROV-O](https://www.w3.org/TR/prov-o/)。Head 有一个 np:Nanopublication 及三条图引用。Assertion 用 rdf:Statement 记录命题和条件，避免把否定、假设或冲突无条件断言成事实。Provenance 由断言图回链文献与 OA 文本选择器。PublicationInfo 将生成软件同论文作者区分开。
- CE 词汇前缀为 `urn:claim-evidence:v1:`。URI 中的 SHA-256 来自软件版本和排序、无额外空白的 UTF-8 JSON 记录。局部标识不具备公共注册、签名或 Trusty URI 的保证。可用 RDFLib 7.1.4 在独立环境验证，正式运行仅需标准库和相应的原文读取工具。

```python
from rdflib import Dataset
def read_quads(path, fmt):
    ds = Dataset()
    ds.parse(path, format=fmt)
    return set(ds.quads((None, None, None, None)))
a = read_quads("trial/output/nanopubs.trig", "trig")
b = read_quads("trial/output/nanopubs.nq", "nquads")
assert a == b and len({q[3] for q in a}) == 80
```

## 环境及边界

UTF-8 文本、Markdown、JSON、JSONL、CSV、TSV、TeX 和 XML 使用标准库，JSON 递归记录字段，其余按非空行索引。DOCX 按正文段落、HTML 按解析后行，复杂对象须看原件。PDF 推荐 [Poppler](https://poppler.freedesktop.org/) 的 pdftotext、pdftoppm，Ubuntu 可用 `apt install poppler-utils`。备选 `python3 -m pip install PyMuPDF`，遵守其许可。可选 [Tesseract 5](https://github.com/tesseract-ocr/tesseract) 用于扫描件，`apt install tesseract-ocr tesseract-ocr-eng tesseract-ocr-chi-sim`，环境变量 PAPER_LANG 默认为 eng，中文可设 chi_sim+eng。默认尝试每个 PDF 前三个少于 65 字符的页面，--ocr 0 可关闭。

版面框、表格对齐和小标题是启发式恢复，可能有误。不能靠有数字、引文存在或 review 非空证明语义。脚本不验证所有关系、单位换算、实体同一性、数学推导或特定案例的完整业务约束。资料受限时，标识受阻位置、已有结果和接管需要。反馈请提供依赖版本、最小可分享片段及复现命令。
