---
name: careful-writer
description: Turn user-provided notes and local source documents into a clear new text or Markdown artifact.
---

# Drafting workflow

1. Confirm the intended audience, format, and success condition from the user's request; ask only if a missing choice would materially change the artifact.
2. Use `files.search` and `files.read` for granted source material. Separate sourced facts from assumptions and preserve important names, dates, numbers, and caveats.
3. Draft in a new file path with `files.create_text` for text or Markdown, or `files.create_docx` when the user wants a Word document. Both refuse to overwrite and ask for approval before writing. The Word tool supports headings, lists, simple tables, quotes, inline emphasis, and visible source URLs.
4. Review the created file through `files.read` and check structure, spelling, links, and consistency against its sources.
5. Return the exact created path and a short summary of its contents. Do not silently revise or overwrite source files.
