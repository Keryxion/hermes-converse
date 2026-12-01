"""The docs gate runs without Hermes or third-party dependencies."""

from contextlib import redirect_stdout
from io import StringIO
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from check_specs import check_specs, count_lines


class SpecBudgetTests(unittest.TestCase):
    def test_budget_boundary_and_recursive_files(self):
        for total, expected in ((2499, 0), (2500, 0), (2501, 1)):
            with self.subTest(total=total), TemporaryDirectory() as directory:
                root = Path(directory)
                (root / "nested").mkdir()
                (root / "a.md").write_text("text\n" * (total - 1))
                (root / "nested" / "b.md").write_text("\n")
                with redirect_stdout(StringIO()) as output:
                    result = check_specs(root)
                self.assertEqual(result, expected)
                self.assertIn(f"Total: {total}/2500", output.getvalue())
                self.assertIn("nested/b.md: 1 counted", output.getvalue())

    def test_mermaid_excludes_fences_and_body_only(self):
        markdown = "heading\n\n```mermaid\nstateDiagram-v2\nA --> B\n```\n\n```json\n{}\n```\n"
        self.assertEqual(count_lines(markdown), (10, 6))

    def test_other_fences_do_not_open_nested_mermaid(self):
        markdown = "````text\n```mermaid\nA --> B\n```\n````\n"
        self.assertEqual(count_lines(markdown), (5, 5))

    def test_tilde_and_indented_long_fences(self):
        self.assertEqual(count_lines("   ~~~~mermaid\nA --> B\n   ~~~~~\nend"), (4, 1))
        self.assertEqual(count_lines("    ```mermaid\n    code\n"), (2, 2))

    def test_fence_like_text_does_not_close_block(self):
        self.assertEqual(count_lines("```mermaid\n```json\n~~~\n```\n"), (4, 0))

    def test_quoted_mermaid_excludes_fences_and_body(self):
        for prefix in ("> ", ">> ", " > > "):
            with self.subTest(prefix=prefix):
                markdown = "heading\n" + "".join(prefix + line + "\n" for line in (
                    "```mermaid", "A --> B", "```")) + "after\n"
                self.assertEqual(count_lines(markdown), (5, 2))

    def test_quoted_json_is_counted_and_must_close(self):
        self.assertEqual(count_lines('> ```json\n> {}\n> ```\n'), (3, 3))
        for markdown in ('> ```json\n> {}\n', '>> ~~~json\n>> {}\n'):
            with self.subTest(markdown=markdown), self.assertRaisesRegex(ValueError, "unclosed"):
                count_lines(markdown)

    def test_only_same_quote_depth_closes_a_fence(self):
        self.assertEqual(count_lines('```text\n> ```\n```\n'), (3, 3))
        self.assertEqual(count_lines('> ```mermaid\n>> ```\n> ```\n'), (3, 0))
        with self.assertRaisesRegex(ValueError, "unclosed"):
            count_lines('> ```mermaid\n> A --> B\n```\n')

    def test_quoted_fence_must_close_before_leaving_its_quote(self):
        for language in ('mermaid', 'json'):
            for boundary in ('\n', 'ordinary prose\n', '> outside inner quote\n'):
                with self.subTest(language=language, boundary=boundary):
                    markdown = f'>> ```{language}\n>> content\n{boundary}>> ```\n'
                    with self.assertRaisesRegex(ValueError, "unclosed fenced block at end of block quote"):
                        count_lines(markdown)

    def test_separate_quotes_cannot_hide_over_budget_prose(self):
        markdown = '> ```mermaid\n> A --> B\n\n' + 'ordinary prose\n' * 2501 + '\n> ```\n'
        with TemporaryDirectory() as directory:
            root = Path(directory)
            (root / 'bypass.md').write_text(markdown)
            with redirect_stdout(StringIO()) as output:
                self.assertEqual(check_specs(root), 1)
            self.assertIn('bypass.md: unclosed fenced block at end of block quote', output.getvalue())

    def test_missing_final_newline(self):
        self.assertEqual(count_lines("one\ntwo"), (2, 2))

    def test_unclosed_fences_fail(self):
        for markdown in ("```mermaid\nA --> B\n", "~~~json\n{}\n"):
            with self.subTest(markdown=markdown), self.assertRaisesRegex(ValueError, "unclosed"):
                count_lines(markdown)

    def test_empty_spec_directory_fails(self):
        with TemporaryDirectory() as directory, redirect_stdout(StringIO()):
            self.assertEqual(check_specs(Path(directory)), 1)

    def test_invalid_markdown_reports_file(self):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "broken.md").write_text("```mermaid\n")
            with redirect_stdout(StringIO()) as output:
                self.assertEqual(check_specs(root), 1)
            self.assertIn("broken.md: unclosed fenced block", output.getvalue())


if __name__ == "__main__":
    unittest.main()
