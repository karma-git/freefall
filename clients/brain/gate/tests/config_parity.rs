//! Differential test: the Rust brain's config rules against Python's results.
//!
//! `tests/fixtures/config_cases.json` is written by the dev repo's config
//! parity generator from the Python config itself: risk_threshold values as
//! TOML gives them (floats over every size and sign, the edges of 0 to 1 and
//! of a percent, integers, booleans, strings), each with the float it loads
//! as or the words it is refused with (public #3415). Any difference fails.
//! `tests/test_config_parity_fixture.py` (Python) checks the fixture still
//! matches the Python config.

use std::path::PathBuf;

use freefall_gate::config::{Setting, risk_threshold};
use freefall_pycompat::text::float_repr;
use serde_json::Value;

fn cases() -> Vec<Value> {
    let p = PathBuf::from(env!("CARGO_MANIFEST_DIR")).join("tests/fixtures/config_cases.json");
    let v: Value = serde_json::from_str(&std::fs::read_to_string(p).unwrap()).unwrap();
    v["cases"].as_array().unwrap().clone()
}

fn rust(input: &Value) -> Value {
    let (kind, raw) = input.as_object().unwrap().iter().next().unwrap();
    let got = match kind.as_str() {
        "float" => {
            let s = raw.as_str().unwrap();
            let x: f64 = s.parse().unwrap();
            // The input is Python's repr: the Rust one must read the same.
            assert_eq!(float_repr(x), s, "float_repr of {s}");
            risk_threshold(Setting::Float(x))
        }
        "int" => risk_threshold(Setting::Int(raw.as_i64().unwrap())),
        "bool" => risk_threshold(Setting::Bool(raw.as_bool().unwrap())),
        "str" => risk_threshold(Setting::Text(raw.as_str().unwrap())),
        other => panic!("unknown case kind {other}"),
    };
    let mut out = serde_json::Map::new();
    out.insert("in".into(), input.clone());
    match got {
        Ok(x) => out.insert("ok".into(), Value::String(float_repr(x))),
        Err(why) => out.insert("err".into(), Value::String(why)),
    };
    Value::Object(out)
}

#[test]
fn every_risk_threshold_loads_or_is_refused_like_python() {
    let cases = cases();
    assert!(cases.len() > 3000, "{} cases", cases.len());
    let bad: Vec<_> = cases.iter().filter(|c| rust(&c["in"]) != **c).collect();
    assert!(
        bad.is_empty(),
        "{} of {} cases differ, first: {:?} rust {:?}",
        bad.len(),
        cases.len(),
        bad[0],
        rust(&bad[0]["in"])
    );
}

#[test]
fn the_fixture_has_both_outcomes_of_each_kind() {
    let cases = cases();
    for (kind, ok, err) in [
        ("float", true, true),
        ("int", true, true),
        ("bool", false, true),
        ("str", false, true),
    ] {
        let of: Vec<_> = cases.iter().filter(|c| c["in"].get(kind).is_some()).collect();
        assert_eq!(of.iter().any(|c| c.get("ok").is_some()), ok, "{kind} ok");
        assert_eq!(of.iter().any(|c| c.get("err").is_some()), err, "{kind} err");
    }
}
