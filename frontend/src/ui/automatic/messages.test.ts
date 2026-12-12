declare const require: any;
import { automaticIssueMessage, automaticRetention, automaticSchedule, automaticText } from "./messages";

const test = require("node:test").test;
const assert = require("node:assert/strict");

test("automatic onboarding names and accessible choices are localized without transforming the user's text", () => {
  const place = "Garagem · $& {place}";
  assert.equal(automaticText("pt-BR", "guidedTitle", { place }), "Avisar quando uma pessoa aparecer na área " + place);
  assert.equal(automaticText("en", "guidedTitle", { place }), "Notify me when someone appears in " + place);
  for (const key of ["photos", "textOnly", "savePhotos", "allowResume", "allowResumeOne", "startActivity", "saveLater", "edit", "pauseActivity"] as const) {
    assert.notEqual(automaticText("en", key), automaticText("pt-BR", key));
  }
  assert.match(automaticText("en", "allowResumeOne"), /the activity /);
  assert.match(automaticText("pt-BR", "allowResume"), /as atividades /);
});

test("image and event retention use localized numbers, singulars and plurals", () => {
  assert.match(automaticRetention("pt-BR", "retention", 1), /1 hora\.$/);
  assert.match(automaticRetention("en", "eventRetention", 1), /1 hour\.$/);
  assert.match(automaticRetention("pt-BR", "eventRetention", 12.5), /12,5 horas\.$/);
  assert.match(automaticRetention("en", "photoChoice", 24), /24 hours\.$/);
  assert.equal(automaticRetention("pt-BR", "retention", NaN), automaticText("pt-BR", "invalidRetention"));
});

test("the schedule preserves its own time zone and switches clock and weekday presentation", () => {
  const schedule = { weekdays: ["mon", "tue"], start_time: "08:00", end_time: "18:00", timezone: "America/Sao_Paulo" };
  assert.match(automaticSchedule("en", schedule), /Monday and Tuesday · 8:00\sAM – 6:00\sPM · America\/Sao_Paulo/);
  assert.match(automaticSchedule("pt-BR", schedule), /Segunda-feira e Terça-feira · 0?8:00 – 18:00 · America\/Sao_Paulo/);
  assert.equal(automaticSchedule("pt-BR", { ...schedule, weekdays: ["unknown"] }), automaticText("pt-BR", "invalidTime"));
  assert.equal(automaticSchedule("en", null), automaticText("en", "always"));
});

test("unknown technical reasons use safe localized guidance", () => {
  for (const reason of ["privacy_policy", "extension_unavailable", "source_preparation_changed", "schedule_invalid", "unknown_reason"]) {
    const key = automaticIssueMessage(reason);
    assert.notEqual(automaticText("en", key), automaticText("pt-BR", key));
    assert.equal(automaticText("en", key).includes(reason), false);
    assert.equal(automaticText("pt-BR", key).includes(reason), false);
  }
});
