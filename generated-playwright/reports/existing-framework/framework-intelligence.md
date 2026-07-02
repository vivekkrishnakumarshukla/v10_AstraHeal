# Existing Playwright Framework Intelligence

- Framework path: `/tmp/tmpllz9iz5z`
- Generated at: `2026-07-02T12:53:09`
- Spec count: **2**
- POM grade: **needs_refactor** (50/100)

## Important mode decision
This mode bypasses requirement parsing, functional testcase generation, and generated Playwright script generation. It executes the provided framework in-place and uses failed-only RCA/self-healing when failures occur.

## Discovered scripts
```json
{}
```

## Directory model
```json
{
  "spec_dirs": [
    "tests",
    "tests/api",
    "tests/ui"
  ],
  "page_dirs": [],
  "page_object_dirs": [],
  "fixture_dirs": [],
  "test_data_dirs": [],
  "utility_dirs": []
}
```

## Strict rules
- Bypass Requirement/Input/Testcase/Generated Playwright phases for this mode.
- Do not copy or overwrite the user's framework into generated-playwright.
- Execute the framework in-place from the provided folder.
- RCA and self-healing must use failed-tests inventory only.
- Patch failed specs and their imported page/pageObject/helper files only.
- Prefer PageObjects first, then page methods/BasePage/helpers; avoid raw locator fixes inside specs.
- Robust RCA uses five signals before patching: DOM diff, trace timing, HAR diff, fixture/seed diff, and cross-run flakiness frequency.
- Assertion updates are blocked unless the assertion drift classifier marks the change as cosmetic and above semantic threshold.

## Framework Intelligence V2
- HTML: `generated-playwright/reports/existing-framework/framework-intelligence-v2.html`
- RAG chunks indexed: **3**
- Coverage: architecture, technology stack, trigger flows, normal flows, backend/API/DB hints, test data validation, VDI/VM/VPN hints.

## Playwright Framework Alignment
- Aligned for execution: **False**
- Issue count: **5**
- HTML: `generated-playwright/reports/existing-framework/playwright-framework-alignment.html`
  - **blocker**: package.json missing at resolved framework root — Use the auto-detected root or create package.json via approved framework setup before execution.
  - **high**: Playwright dependency not detected — Run npm install for the existing framework or add @playwright/test with approval.
  - **high**: Playwright config not detected — Create a minimal Playwright config with reports/traces/screenshots through approved self-healing.
  - **medium**: Page class folder not detected — Create/use pages/<PageName>.ts and move business actions there during approved fixes.
  - **medium**: PageObject/locator folder not detected — Create/use pageObjects/<PageName>.objects.ts and keep locators separate from test specs.
