//! Local intent for one CLI request. Never derive it from a planner line,
//! task.updated, app content or a prompt summary.
#[derive(Clone, Copy, PartialEq, Eq, Debug)]
pub enum Field {
    Search,
    Draft,
}

fn ordinary(value: &str) -> bool {
    let lower = value.to_lowercase();
    const SENSITIVE: &[&str] = &[
        "pass",
        "secret",
        "private",
        "token",
        "credential",
        "code",
        "login",
        "pin",
        "otp",
        "key",
        "auth",
        "seed",
        "recovery",
        "wallet",
        "account",
        "bank",
        "card",
        "address",
        "phone",
        "email",
        "medical",
        "send",
        "publish",
        "message",
        "submit",
        "delete",
        "sudo",
        "bash",
        "shell",
        "curl",
        "exec",
        "command",
        "terminal",
        "reboot",
        "shutdown",
        "install",
        "transfer",
        "payment",
        "purchase",
        "verify",
        "verification",
        "социальн",
        "паспорт",
        "платеж",
        "платёж",
        "оплат",
        "перевед",
        "перевод",
        "подтверж",
        "доступ",
        "выполни",
        "запусти",
        "напиши",
        "размести",
        "парол",
        "секрет",
        "приват",
        "токен",
        "ключ",
        "код",
        "логин",
        "пин",
        "вход",
        "счет",
        "счёт",
        "карт",
        "банк",
        "телефон",
        "почт",
        "адрес",
        "отправ",
        "публи",
        "сообщ",
        "удали",
        "команд",
    ];
    if value.chars().count() > 48 || SENSITIVE.iter().any(|s| lower.contains(s)) {
        return false;
    }
    if lower.split(' ').any(|word| {
        matches!(
            word,
            "rm" | "cat"
                | "ls"
                | "sh"
                | "git"
                | "wget"
                | "run"
                | "chmod"
                | "kill"
                | "ssh"
                | "ping"
                | "buy"
                | "pay"
                | "dm"
                | "sms"
                | "cvv"
                | "ssn"
                | "api"
                | "пароль"
        )
    }) {
        return false;
    }
    let mut digits = 0;
    let mut substantial = false;
    for word in value.split(' ') {
        let letters = word.trim_end_matches(|c: char| c.is_ascii_digit());
        digits += word.len() - letters.len();
        let n = letters.chars().count();
        let latin = letters.chars().all(|c| c.is_ascii_alphabetic());
        let russian = letters.chars().all(|c| matches!(c, 'А'..='я' | 'ё' | 'Ё'));
        let upper = letters.chars().filter(|c| c.is_uppercase()).count();
        if word.is_empty()
            || !(latin || russian)
            || n > 18
            || digits > 2
            || (upper > 1 && !(upper == n && n <= 4))
            || (upper == 1 && !letters.starts_with(char::is_uppercase))
            || (letters.len() != word.len() && n != 0 && (n < 3 || upper != 1))
        {
            return false;
        }
        substantial |= n >= 3
            && upper < n
            && letters.to_lowercase().contains([
                'a', 'e', 'i', 'o', 'u', 'y', 'а', 'е', 'ё', 'и', 'о', 'у', 'ы', 'э', 'ю', 'я',
            ]);
    }
    substantial
}

fn clause(input: &str) -> Option<(Field, String)> {
    let input = input.trim();
    let (prefix, rest) = input.split_once(['"', '«'])?;
    let end = if input[prefix.len()..].starts_with('"') {
        '"'
    } else {
        '»'
    };
    let value = rest.strip_suffix(end)?;
    let field = match prefix.trim_end().to_lowercase().as_str() {
        "search" | "search for" | "find" | "найди" | "поищи" | "введи в поиск" => Field::Search,
        "name the playlist draft"
        | "draft playlist title"
        | "назови черновик плейлиста"
        | "название черновика плейлиста" => Field::Draft,
        _ => return None,
    };
    ordinary(value).then(|| (field, value.to_owned()))
}

pub(crate) fn intents(task: &str) -> std::collections::VecDeque<(Field, String)> {
    if task.len() > 1024 || task.chars().any(char::is_control) {
        return Default::default();
    }
    // Reject the entire request if any clause is unclear or sensitive.
    task.split(';').map(clause).collect::<Option<_>>().unwrap_or_default()
}

#[test]
fn explicit_edits_only() {
    assert_eq!(
        intents("Найди «Portal2»; назови черновик плейлиста «Летние вечера»").len(),
        2
    );
    for value in [
        "123456",
        "AB12",
        "Dota 1234",
        "pAssWord",
        "секрет",
        "My token",
        "sudo reboot",
        "aBcdEf",
        "Pоrtal",
        "a@example.org",
        "one\ntwo",
        "send message",
        "пароль",
        "rm -rf",
        "код 12",
    ] {
        assert!(intents(&format!("search \"{value}\"")).is_empty(), "{value}");
    }
    for task in [
        "read \"Portal2\"",
        "search «Portal2» and send",
        "search «Portal2»; publish",
    ] {
        assert!(intents(task).is_empty());
    }
}
