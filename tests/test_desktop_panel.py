"""The Desktop half (desktop/plugin.js) as a file: it imports only what the Desktop loader resolves, never renders
text as HTML, never reaches the network or the app's internals, and stays loadable by the browser preview."""
import importlib.util
import os
import re
import unittest

from tests_support import PLUGIN_DIR, ROOT

PLUGIN = os.path.join(PLUGIN_DIR, "desktop", "plugin.js")


def source():
    with open(PLUGIN, encoding="utf-8") as fh:
        return fh.read()


class DesktopPanelFileCase(unittest.TestCase):
    def test_imports_only_what_the_desktop_loader_resolves(self):
        modules = re.findall(r"^import\s[^;]*?from\s*'([^']+)'", source(), re.MULTILINE | re.DOTALL)
        self.assertTrue(modules)
        self.assertLessEqual(set(modules), {"@hermes/plugin-sdk", "react", "react/jsx-runtime"})

    def test_what_an_older_desktop_lacks_is_not_imported_by_name(self):
        """A named import the host does not export is a syntax error: the pane and the chip would go with it."""
        named = re.search(r"^import \{([^}]*)\} from '@hermes/plugin-sdk'", source(), re.MULTILINE).group(1)
        self.assertEqual({n.strip() for n in named.split(",")}, {"atom", "Button", "host", "PALETTE_AREA", "PANES_AREA",
                                                                 "STATUSBAR_AREAS", "useValue"})

    def test_no_html_injection_network_or_dynamic_code(self):
        text = source()
        for pattern in (r"dangerouslySetInnerHTML", r"\.innerHTML\b", r"\.outerHTML\b", r"insertAdjacentHTML",
                        r"\beval\(", r"new\s+Function\(", r"\bimport\(", r"\bfetch\(", r"XMLHttpRequest",
                        r"new\s+WebSocket\(", r"hermesDesktop", r"createElement\(\s*['\"]script",
                        r"querySelector", r"localStorage", r"sessionStorage"):
            with self.subTest(pattern=pattern):
                self.assertIsNone(re.search(pattern, text))

    def test_buttons_only_build_foreman_commands(self):
        commands = re.findall(r"command:\s*[`'](/[^`'$ ]+)", source())
        self.assertTrue(commands)
        self.assertTrue(all(c == "/foreman" for c in commands), commands)

    def test_a_narrow_header_cuts_its_words_and_never_its_buttons(self):
        def rule(name):
            return re.search(r"(?m)^\." + name + r"\{([^}]*)\}", source()).group(1)
        self.assertIn("flex-shrink:0", rule("fm-head-do"))
        for part in ("min-width:0", "overflow:hidden", "text-overflow:ellipsis", "white-space:nowrap"):
            self.assertIn(part, rule("fm-sub"))

    def test_preview_can_rewrite_it_as_a_classic_script(self):
        spec = importlib.util.spec_from_file_location("panel_preview_build",
                                                      os.path.join(ROOT, "examples", "panel-preview", "build.py"))
        build = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(build)
        out = build.classic(source())
        self.assertNotRegex(out, r"(?m)^\s*(import|export)\b")
        self.assertIn("window.__FOREMAN_PLUGIN__ = {", out)


if __name__ == "__main__":
    unittest.main()
