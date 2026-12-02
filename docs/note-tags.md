# Note tags

A session's progress notes start with one kind tag, always English and lower case. The tag is
what the milestone page reads to sort the status history and to count it .
The rule itself lives in the ckdbs repository, `docs/rules/rule-workflow-mode.md` ("Note tags");
the runner tells every run the same list in its start prompt (`NOTE_TAGS_TXT` in `runner/executor.py`).

| Tag | Shown as | The note records |
|---|---|---|
| `[implemented]` | 구현 | something built or changed |
| `[improved]` | 개선 | a measured thing made better, with the number |
| `[measured]` | 측정 | a measurement taken |
| `[benchmark]` | 벤치마킹 | a benchmark run against a baseline or another build |
| `[experiment]` | 실험(연구) | an experiment or research run to learn something |
| `[poc]` | 개념검증 | the smallest build that shows an idea works or not |
| `[error]` | 오류 | something that failed or broke |
| `[hypothesis]` | 가설 | a premise before it is tested |
| `[verified]` | 검증됨 | a hypothesis or bar that held |
| `[refuted]` | 가설 반박됨 | a hypothesis or bar that missed |
| `[discarded]` | 폐기 | work dropped or left unlanded |
| `[opened]` | — | the milestone or a stage taken up |
| `[paused]` | — | work set aside to be continued, and what it waits on |
| `[stopped]` | — | work ended before its close, and why |

A translated or re-spelled tag is not read: the note falls back to a keyword reading of its words, and the
page marks that grouping as an inference. Events without a tag (older notes, the runner's own events) are
classified by the stage marker they came with, or by keywords.
