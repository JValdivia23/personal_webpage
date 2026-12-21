"""Browser regression: python3 scripts/check-ai-family-view.py [--url LIVE_URL].

Requires Playwright and Chromium. By default serves the existing `out` build
on an ephemeral local port. Uses private contexts; never clears user settings.
Checks rendered circle/line geometry, not just tooltip payload names.
"""

import argparse
from collections import Counter
from functools import partial
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
import re
from threading import Thread

from playwright.sync_api import expect, sync_playwright


ROOT = Path(__file__).resolve().parent.parent
MODELS = json.loads((ROOT / "src/data/ai-models.json").read_text())["models"]
INDEX_VERSION = json.loads((ROOT / "src/data/ai-models.json").read_text())["intelligenceIndexVersion"]
PAGE_SOURCE = (ROOT / "src/app/agentic-ai/page.tsx").read_text()
DEFAULT_HIDDEN = set(re.findall(
    r'"([^"]+)"', PAGE_SOURCE.split("const DEFAULT_HIDDEN_IDS", 1)[1].split("]);", 1)[0],
))
FILTER_VERSION = re.search(r"const FILTER_VERSION\s*=\s*(\d+)", PAGE_SOURCE).group(1)
EFFORT = re.compile(r"^(.*?)\s+\((non-reasoning|minimal|low|medium|high|xhigh|max|persistent)( with fallback)?\)$", re.I)
EFFORT_ORDER = {"non-reasoning": 0, "minimal": 1, "low": 2, "medium": 3, "high": 4, "xhigh": 5, "max": 6, "persistent": 7}


def family(model):
    match = EFFORT.match(model["shortName"])
    return model["provider"], match[1] if match else model["id"]


def effort(model):
    match = EFFORT.match(model["shortName"])
    return match[2].lower() if match else None


def expand(selected):
    families = {family(model) for model in selected}
    ids = {model["id"] for model in selected}
    return [model for model in MODELS if model["id"] in ids or (
        family(model) in families and effort(model) != "non-reasoning"
    )]


def check_chart(page, selected, metric="intelligenceIndex", cost="blendedPrice"):
    expected = {model["id"] for model in selected if isinstance(model.get(metric), (int, float))
                and isinstance(model.get(cost), (int, float)) and model[cost] > 0}
    circles = page.locator("svg g[data-model-id]").evaluate_all("""els => Object.fromEntries(els.map(el => {
      const circle = el.querySelector('circle');
      return [el.dataset.modelId, [Number(circle.getAttribute('cx')), Number(circle.getAttribute('cy'))]];
    }))""")
    assert set(circles) == expected, f"Wrong plotted models: missing={expected - circles.keys()}, extra={circles.keys() - expected}"
    if page.get_by_role("button", name="Family view on", exact=True).count() == 0:
        return expected
    expected_segments = []
    groups = {}
    for model in selected:
        groups.setdefault(family(model), []).append(model)
    for group in groups.values():
        ordered = sorted(group, key=lambda model: EFFORT_ORDER.get(effort(model), -1))
        for previous, current in zip(ordered, ordered[1:]):
            if previous["id"] in circles and current["id"] in circles:
                expected_segments.append(circles[previous["id"]] + circles[current["id"]])
    actual_segments = page.locator(".model-family-connection line").evaluate_all("""els => els.map(el =>
      ['x1', 'y1', 'x2', 'y2'].map(attr => Number(el.getAttribute(attr))))""")
    rounded = lambda segments: Counter(tuple(round(value, 4) for value in segment) for segment in segments)
    assert rounded(expected_segments) == rounded(actual_segments), "Family connections must end at their actual variant circles"
    return expected


def check_unplotted(page, models, plotted):
    expected = {model["shortName"] for model in models if model["id"] not in plotted} if plotted else set()
    listed = page.locator("main.min-w-0 details li").all_text_contents()
    assert set(listed) == expected, "Unplotted variants must be disclosed when the chart has points"


def check_selection(page, selected):
    actual = set(page.locator('#model-filter-content button[data-model-id][aria-pressed="true"]').evaluate_all(
        "els => els.map(el => el.dataset.modelId)",
    ))
    assert actual == {model["id"] for model in selected}, "Models panel and chart selection must agree"


def check_overall_rankings(page, models):
    expected = sorted(model["shortName"] for model in models if model["intelligenceIndex"] is not None)
    ticks = page.locator(".recharts-yAxis-tick-labels text")
    expect(ticks).to_have_count(len(expected))
    # Recharts wraps long labels into separate SVG spans, one per line.
    labels = ticks.evaluate_all("""ticks => ticks.map(tick =>
      Array.from(tick.querySelectorAll('tspan'), line => line.textContent).join(' ')
    )""")
    assert sorted(labels) == expected, f"Unexpected score-only rankings: {labels}"


def run_context(browser, url, saved_hidden=None, mobile=False, saved_version=None, expected_hidden=None):
    context = browser.new_context(viewport={"width": 390 if mobile else 1440, "height": 1000},
                                  has_touch=mobile, is_mobile=mobile)
    if saved_hidden is not None:
        context.add_init_script("""if (!sessionStorage.getItem('selection-seeded')) {
          localStorage.setItem('filterVersion', %s);
          localStorage.setItem('hiddenModelIds', %s);
          sessionStorage.setItem('selection-seeded', 'true');
        }""" % (json.dumps(saved_version or FILTER_VERSION), json.dumps(json.dumps(sorted(saved_hidden)))))
    page = context.new_page()
    page.goto(url, wait_until="networkidle", timeout=90000)
    page.get_by_role("button", name="Models", exact=True).click()
    hidden = DEFAULT_HIDDEN if saved_hidden is None else saved_hidden
    if saved_hidden is not None and saved_version and saved_version != FILTER_VERSION:
        hidden = hidden | DEFAULT_HIDDEN
    if expected_hidden is not None:
        hidden = expected_hidden
    selected = [model for model in MODELS if model["id"] not in hidden]
    saved = page.evaluate("localStorage.getItem('hiddenModelIds')")
    check_selection(page, selected)
    assert set(json.loads(saved)) == hidden, "Saved hidden IDs must match the loaded selection"
    check_chart(page, selected)
    page.get_by_role("button", name="Family view off", exact=True).click()
    expanded = expand(selected)
    check_selection(page, expanded)
    for label, cost in [("Price / 1M tokens", "blendedPrice"), ("Total cost to run", "costToRunIndex"),
                        ("Cost per task", "costPerTask")]:
        page.get_by_role("button", name=label, exact=True).click()
        check_chart(page, expanded, cost=cost)
    for label, metric in [("Coding Ability", "codingIndex"), ("Knowledge Work", "knowledgeWorkIndex"),
                          ("Scientific Capability", "scienceIndex"), ("General Capability", "generalIndex")]:
        page.get_by_role("button", name=re.compile("^" + label + r"\s*Local v5")).click()
        check_chart(page, expanded, metric=metric, cost="costPerTask")
    # The mode must survive chart remounts when visiting Documentation.
    page.get_by_role("button", name="Documentation", exact=True).click()
    check_selection(page, expanded)
    page.get_by_role("button", name="Documentation", exact=True).click()
    assert page.get_by_role("button", name="Family view on", exact=True).count() == 1
    # Individual toggles in Family view edit the shared temporary selection.
    extra = next(model for model in expanded if model not in selected)
    page.locator(f'#model-filter-content button[data-model-id="{extra["id"]}"]').click()
    check_selection(page, [model for model in expanded if model != extra])
    check_chart(page, [model for model in expanded if model != extra], metric="generalIndex", cost="costPerTask")
    page.get_by_role("button", name="Family view on", exact=True).click()
    check_selection(page, selected)
    assert page.evaluate("localStorage.getItem('hiddenModelIds')") == saved, "Family mode must not overwrite saved choices"
    page.reload(wait_until="networkidle")
    page.get_by_role("button", name="Models", exact=True).click()
    check_selection(page, selected)
    assert page.get_by_role("button", name="Family view off", exact=True).count() == 1
    context.close()


def check_effort_families(browser, url):
    """Verify highest-effort defaults, effort-specific costs, and actual connections."""
    families = [
        ("OpenAI", "GPT-6.2 Sol", "max", 5),
        ("OpenAI", "GPT-6.2 Astra", "max", 5),
        ("OpenAI", "GPT-6.3 Astra", "persistent", 6),
        ("Google", "Gemini 4 Neon", "xhigh", 4),
        ("Google", "Gemini Helium", "xhigh", 5),
        ("Anthropic", "Claude Opus 5.6", "max", 5),
        ("Anthropic", "Claude Sonnet 5.6", "max", 5),
        ("DeepSeek", "DeepSeek V4.1 Flash 1214", "max", 2),
        ("Z.ai", "GLM-5.4", "max", 3),
        ("Meta", "Muse Ember", "max", 2),
        ("Meta", "Muse Ember 1.1", "max", 1),
    ]
    context = browser.new_context(viewport={"width": 1440, "height": 1000})
    page = context.new_page()
    page.goto(url, wait_until="networkidle", timeout=90000)
    assert page.get_by_role("button", name=re.compile(r"^Overall Intelligence.*AA v" + re.escape(INDEX_VERSION))).count() == 1
    page.get_by_role("button", name="Models", exact=True).click()
    for provider, name, default_effort, count in families:
        variants = [model for model in MODELS if family(model) == (provider, name)]
        assert len(variants) == count
        for model in variants:
            button = page.locator(f'#model-filter-content button[data-model-id="{model["id"]}"]')
            assert button.get_attribute("aria-pressed") == ("true" if effort(model) == default_effort else "false")
    saved = page.evaluate("localStorage.getItem('hiddenModelIds')")
    page.get_by_role("button", name="Family view off", exact=True).click()
    for provider, name, _default_effort, _count in families:
        variants = [model for model in MODELS if family(model) == (provider, name)]
        page.get_by_role("button", name=f"Show only {name}", exact=True).click()
        check_selection(page, variants)
        for label, cost in [("Price / 1M tokens", "blendedPrice"), ("Total cost to run", "costToRunIndex"),
                            ("Cost per task", "costPerTask")]:
            page.get_by_role("button", name=label, exact=True).click()
            plotted = check_chart(page, variants, cost=cost)
            check_unplotted(page, variants, plotted)
            if cost == "costPerTask":
                for model in variants:
                    value = model.get(cost)
                    if model["id"] not in plotted:
                        continue
                    page.locator(f'svg g[data-model-id="{model["id"]}"] circle').hover()
                    tooltip = page.locator(".recharts-tooltip-wrapper")
                    expect(tooltip).to_contain_text(model["shortName"])
                    expected_cost = f"${value:.4f}" if value < 0.01 else f"${value:.2f}"
                    expect(tooltip.locator(".text-emerald-400")).to_have_text(expected_cost)
        page.get_by_role("button", name="Documentation", exact=True).click()
        check_overall_rankings(page, variants)
        page.get_by_role("button", name="Documentation", exact=True).click()
    page.get_by_role("button", name="Family view on", exact=True).click()
    assert page.evaluate("localStorage.getItem('hiddenModelIds')") == saved
    context.close()


def check_new_releases(browser, url):
    """Verify December releases and distinguish missing costs from missing scores."""
    ids = {"tencent-hy4-flash", "qwen4-35b-a3b", "glm-5-4", "glm-5-4-high", "glm-5-4-low",
           "minimax-m4", "ling-3-2-flash", "muse-ember-1-1", "muse-glimmer-1-5"}
    releases = [model for model in MODELS if model["id"] in ids]
    assert len(releases) == len(ids)
    context = browser.new_context(viewport={"width": 1440, "height": 1000})
    page = context.new_page()
    page.goto(url, wait_until="networkidle", timeout=90000)
    page.get_by_role("button", name="Models", exact=True).click()
    for model in releases:
        button = page.locator(f'#model-filter-content button[data-model-id="{model["id"]}"]')
        assert button.get_attribute("aria-pressed") == (
            "false" if model["id"] in {"glm-5-4-high", "glm-5-4-low"} else "true"
        )
    normal = [model for model in MODELS if model["id"] not in DEFAULT_HIDDEN]
    saved = page.evaluate("localStorage.getItem('hiddenModelIds')")
    page.get_by_role("button", name="Family view off", exact=True).click()
    page.get_by_role("button", name="Clear All", exact=True).click()
    for model in releases:
        page.locator(f'#model-filter-content button[data-model-id="{model["id"]}"]').click()
    check_selection(page, releases)
    for label, cost in [("Price / 1M tokens", "blendedPrice"), ("Total cost to run", "costToRunIndex"),
                        ("Cost per task", "costPerTask")]:
        page.get_by_role("button", name=label, exact=True).click()
        plotted = check_chart(page, releases, cost=cost)
        check_unplotted(page, releases, plotted)
    page.get_by_text("Terminal / System Ops v4.1", exact=True).click()
    check_chart(page, releases, metric="terminalbenchV41", cost="costPerTask")
    page.get_by_role("button", name=re.compile(r"^Overall Intelligence")).click()
    page.get_by_role("button", name="Documentation", exact=True).click()
    check_overall_rankings(page, releases)
    page.get_by_role("button", name="Documentation", exact=True).click()
    # Ling now publishes costs. Pick a currently scored model without costs
    # rather than hardcoding yesterday's source gap into this empty-state test.
    unpriced = next(model for model in MODELS if (
        isinstance(model.get("intelligenceIndex"), (int, float))
        and all(model.get(key) is None for key in ("blendedPrice", "costToRunIndex", "costPerTask"))
        and model.get("code2videoElo") is None
    ))
    page.get_by_role("button", name="Clear All", exact=True).click()
    page.locator(f'#model-filter-content button[data-model-id="{unpriced["id"]}"]').click()
    check_selection(page, [unpriced])
    for label, cost in [("Price / 1M tokens", "blendedPrice"), ("Total cost to run", "costToRunIndex"),
                        ("Cost per task", "costPerTask")]:
        page.get_by_role("button", name=label, exact=True).click()
        check_chart(page, [unpriced], cost=cost)
        expect(page.get_by_text("Scores are available, but pricing or evaluation costs are missing", exact=False)).to_be_visible()
    page.get_by_role("button", name=re.compile("^Video Creation in Code")).click()
    expect(page.get_by_text("No selected models have Video Creation in Code scores.", exact=False)).to_be_visible()
    page.get_by_role("button", name="Family view on", exact=True).click()
    check_selection(page, normal)
    assert page.evaluate("localStorage.getItem('hiddenModelIds')") == saved
    context.close()


class Handler(SimpleHTTPRequestHandler):
    def do_GET(self):
        if self.path.startswith("/personal_webpage"):
            self.path = self.path[len("/personal_webpage"):] or "/"
        if self.path == "/agentic-ai":
            self.path = "/agentic-ai.html"
        super().do_GET()

    def log_message(self, *_args):
        pass


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--url", help="Test a deployed page instead of the local static export")
    args = parser.parse_args()
    server = None
    if not args.url:
        server = ThreadingHTTPServer(("127.0.0.1", 0), partial(Handler, directory=str(ROOT / "out")))
        Thread(target=server.serve_forever, daemon=True).start()
        args.url = f"http://127.0.0.1:{server.server_port}/personal_webpage/agentic-ai"
    try:
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch(headless=True)
            run_context(browser, args.url)
            print("PASS: fresh defaults, shared family selection, actual connections, all cost modes/categories, mode restore")
            # Keep the September DeepSeek selected and the 1214 release hidden.
            selected = {
                "claude-fable-5-2", "gpt-6-1-terra", "gpt-6-1-terra-non-reasoning",
                "muse-ember", "deepseek-v4-1-flash-0910",
            }
            run_context(browser, args.url, {model["id"] for model in MODELS} - selected)
            print("PASS: saved max-only selection, non-reasoning override, and independent DeepSeek release toggles")
            run_context(browser, args.url, {"muse-ember", "deepseek-v4-1-flash"},
                        saved_version="25",
                        expected_hidden=DEFAULT_HIDDEN | {"muse-ember", "deepseek-v4-1-flash-0910"})
            print("PASS: filter-version migration applies defaults and preserves hidden selections across the DeepSeek slug change")
            run_context(browser, args.url, mobile=True)
            print("PASS: touch-sized viewport")
            check_effort_families(browser, args.url)
            print("PASS: effort-family defaults and connections, including Astra Persistent and Helium Minimal; exact cost tooltips and rankings")
            check_new_releases(browser, args.url)
            print("PASS: December releases including Muse Glimmer, default visibility, Terminal-Bench 4.1, missing-cost/score states, score-only rankings and selection restore")
            browser.close()
    finally:
        if server:
            server.shutdown()
            server.server_close()


if __name__ == "__main__":
    main()
