import { test } from "node:test";
import assert from "node:assert/strict";
import { projectRoute } from "../lib/projects.ts";

test("home is the canonical landing route for empty, legacy, and malformed hashes", () => {
  for (const route of ["", "#", "#home", "#home/new", "home/new", "#new", "#%not-encoded"]) {
    assert.equal(projectRoute(route), "home");
  }
});

test("primary console routes and project deep links stay intact", () => {
  for (const route of [
    "projects",
    "robots",
    "worlds",
    "orchestrator",
    "harness",
    "library/policies",
    "library/assets",
    "library/components",
    "settings/general",
    "settings/guardrails",
    "settings/diagnostics",
    "settings/system",
    "project/p_123",
    "session/s_123",
  ]) {
    assert.equal(projectRoute("#" + route), route);
  }
  assert.equal(projectRoute("#session%2Fs_123"), "session/s_123");
});

test("legacy 0.9.1 bookmarks redirect cleanly to new information architecture", () => {
  assert.equal(projectRoute("#policies"), "library/policies");
  assert.equal(projectRoute("#assets"), "library/assets");
  assert.equal(projectRoute("#library"), "library/policies");
  assert.equal(projectRoute("#settings"), "settings/general");
  assert.equal(projectRoute("#agents"), "orchestrator");
  assert.equal(projectRoute("#settings/agents"), "orchestrator");
  assert.equal(projectRoute("#nerv-harness"), "harness");
  assert.equal(projectRoute("#settings/policies"), "library/policies");
  assert.equal(projectRoute("#settings/assets"), "library/assets");
  assert.equal(projectRoute("#settings/components"), "library/components");
  assert.equal(projectRoute("#settings/schemes"), "settings/guardrails");
  assert.equal(projectRoute("#settings/updates"), "settings/system");
  assert.equal(projectRoute("#settings/about"), "settings/system");
});
