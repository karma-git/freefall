//! Safety settings the brain refuses at load, word for word with
//! `freefall/config.py` (`_checked` for a number field, then
//! `risk_threshold_error`). The Rust brain reads no config file yet; when it
//! does, these are its rules. `tests/config_parity.rs` checks them against
//! the Python results in `tests/fixtures/config_cases.json`.

use freefall_pycompat::text::{float_repr, repr};

/// One config value as TOML gives it (TOML integers are 64-bit).
#[derive(Debug, Clone, Copy, PartialEq)]
pub enum Setting<'a> {
    Bool(bool),
    Int(i64),
    Float(f64),
    Text(&'a str),
}

/// A number setting: an integer or a float, never a boolean or a string
/// (Python's `_checked`). An integer reads as the nearest float.
pub fn number(key: &str, value: Setting) -> Result<f64, String> {
    let got = match value {
        Setting::Int(i) => return Ok(i as f64),
        Setting::Float(x) => return Ok(x),
        Setting::Bool(true) => "True".to_string(),
        Setting::Bool(false) => "False".to_string(),
        Setting::Text(s) => repr(s),
    };
    Err(format!("config {} must be a number, got {got}", repr(key)))
}

/// Why `value` cannot be risk_threshold, or None when it can. The risk
/// score is a fraction from 0 to 1 and the gate asks at or above the
/// threshold, so a value above 1 never asks: 60 written for 60% turned the
/// risk check off (public #3415). Refused, never rescaled; a value that
/// reads as a percent gets the fraction to use instead.
pub fn risk_threshold_error(value: f64) -> Option<String> {
    if value.is_finite() && (0.0..=1.0).contains(&value) {
        return None;
    }
    let mut why = format!("risk_threshold must be between 0 and 1, not {}", float_repr(value));
    if value.is_finite() && value > 1.0 && value <= 100.0 {
        why.push_str(&format!(
            "; it is a fraction, so use {} for {}%",
            float_repr(value / 100.0),
            float_repr(value)
        ));
    }
    Some(why)
}

/// The risk_threshold a config value sets, or why it is refused.
pub fn risk_threshold(value: Setting) -> Result<f64, String> {
    let x = number("risk_threshold", value)?;
    match risk_threshold_error(x) {
        Some(why) => Err(why),
        None => Ok(x),
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn a_percent_is_refused_with_the_fraction_to_use() {
        assert_eq!(
            risk_threshold(Setting::Int(60)).unwrap_err(),
            "risk_threshold must be between 0 and 1, not 60.0; it is a fraction, so use 0.6 for 60.0%"
        );
        assert_eq!(
            risk_threshold(Setting::Float(1.5)).unwrap_err(),
            "risk_threshold must be between 0 and 1, not 1.5; it is a fraction, so use 0.015 for 1.5%"
        );
    }

    #[test]
    fn outside_zero_to_one_is_refused() {
        for (x, want) in [
            (-1.0, "-1.0"),
            (f64::NAN, "nan"),
            (f64::INFINITY, "inf"),
            (100.5, "100.5"),
        ] {
            assert_eq!(
                risk_threshold(Setting::Float(x)).unwrap_err(),
                format!("risk_threshold must be between 0 and 1, not {want}")
            );
        }
    }

    #[test]
    fn zero_the_default_and_one_load() {
        assert_eq!(risk_threshold(Setting::Int(0)), Ok(0.0));
        assert_eq!(risk_threshold(Setting::Float(0.6)), Ok(0.6));
        assert_eq!(risk_threshold(Setting::Int(1)), Ok(1.0));
        assert_eq!(risk_threshold(Setting::Float(-0.0)), Ok(-0.0));
    }

    #[test]
    fn a_string_or_a_boolean_is_refused() {
        assert_eq!(
            risk_threshold(Setting::Text("0.6")).unwrap_err(),
            "config 'risk_threshold' must be a number, got '0.6'"
        );
        assert_eq!(
            risk_threshold(Setting::Bool(true)).unwrap_err(),
            "config 'risk_threshold' must be a number, got True"
        );
    }
}
