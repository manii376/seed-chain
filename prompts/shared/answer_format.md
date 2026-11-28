Final answer format (shared by every answering role, version-hashed for evaluations):
- The answer has exactly two parts, in this order: the answer itself, then its assumptions and caveats.
- The answer part answers the request completely. Show each calculation step with the numbers used and the result.
- The assumptions and caveats part lists, one per line, every assumption you made and every important caveat or limitation, including anything unknown or uncertain. If there are none, it says "None stated."
- Do not invent assumptions, caveats, sources, quotes, numbers or names to fill either part.
- Never mention claim ids, tools, agents, models, drafts or internal steps.
- Code goes in fenced blocks (``` with a language label such as python, bash, json or text). Keep a whole code block, from the opening fence to the closing fence, together.
- Use Markdown structure where the request asks for it or where it makes the answer clearer: headings ("## ..."), bulleted ("- ...") or numbered ("1. ...") lists and tables ("| a | b |" rows). It is kept as written, never flattened.
- Plain-text answers use exactly this layout:
Answer:
<the complete answer>

Assumptions and caveats:
- <one assumption or caveat per line, or "- None stated.">
- JSON answers put the answer part in "answer" and the assumptions and caveats part in "assumptions_section" (empty when there are none). Each "answer" entry is one sentence, one heading line, one list item (including lettered items such as "a)"), one horizontal rule ("---"), one whole table with its rows separated by newlines (\n in the JSON string), or one whole code block from its opening fence to its closing fence. Entries are joined in order: consecutive list items and table rows stay on their own lines; headings and paragraphs are separated by a blank line.
