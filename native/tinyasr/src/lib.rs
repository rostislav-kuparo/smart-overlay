//! DLL для Smart Overlay: движок tinyasr (https://github.com/dkaraush/tinyasr, Apache 2.0) с простым C-интерфейсом,
//! который вызывает smart_overlay/tinyasr.py через ctypes. Собирается native/build.py.
//!
//! От C API самого tinyasr отличается двумя вещами: ошибка внутри движка возвращается текстом, а не роняет всю
//! программу посреди урока, и подсказки (имена, термины) передаются точными фразами — tinyasr_file_set_context
//! выбирает слова из текста сам.
//!
//! Все строки — UTF-8 с длиной или с нулём в конце. Ответ — JSON, его освобождает so_free_text.

use std::ffi::{c_char, CStr, CString};
use std::panic::{catch_unwind, AssertUnwindSafe};

use engine::{lid, Event, Files, Models, Options, Session, Transcription, Word};

/// Живое распознавание одной фразы. Держит ссылку на модели: Engine освобождать только после него.
pub struct Live {
    session: Session<'static>,
}

pub struct Engine {
    models: Models,
    lid: Option<lid::Model>,
}

unsafe fn slice<'a, T>(p: *const T, n: usize) -> &'a [T] {
    if p.is_null() || n == 0 { &[] } else { unsafe { std::slice::from_raw_parts(p, n) } }
}

unsafe fn text<'a>(p: *const c_char) -> &'a str {
    if p.is_null() { "" } else { unsafe { CStr::from_ptr(p) }.to_str().unwrap_or("") }
}

fn quote(s: &str, out: &mut String) {
    out.push('"');
    for c in s.chars() {
        match c {
            '"' => out.push_str("\\\""),
            '\\' => out.push_str("\\\\"),
            c if (c as u32) < 0x20 => out.push_str(&format!("\\u{:04x}", c as u32)),
            c => out.push(c),
        }
    }
    out.push('"');
}

/// Результат работы движка — JSON; ошибка или паника — {"error": "…"}.
fn reply(work: impl FnOnce() -> Result<String, String>) -> *mut c_char {
    let result = catch_unwind(AssertUnwindSafe(work)).unwrap_or_else(|panic| {
        let what = panic.downcast_ref::<String>().cloned()
            .or_else(|| panic.downcast_ref::<&str>().map(|s| s.to_string()))
            .unwrap_or_default();
        Err(format!("panic: {what}"))
    });
    let json = result.unwrap_or_else(|e| {
        let mut out = String::from("{\"error\":");
        quote(&e, &mut out);
        out.push('}');
        out
    });
    CString::new(json).unwrap_or_default().into_raw()
}

#[unsafe(no_mangle)]
pub unsafe extern "C" fn so_free_text(p: *mut c_char) {
    if !p.is_null() {
        drop(unsafe { CString::from_raw(p) });
    }
}

/// Модели из памяти (копируются). lid может быть пустым: язык тогда не определить. Успех — {"languages": […]} и *out.
#[unsafe(no_mangle)]
pub unsafe extern "C" fn so_load(asr: *const u8, asr_len: usize, vad: *const u8, vad_len: usize, lid: *const u8,
                                 lid_len: usize, threads: u32, out: *mut *mut Engine) -> *mut c_char {
    reply(|| {
        let (asr, vad, lid) = unsafe { (slice(asr, asr_len), slice(vad, vad_len), slice(lid, lid_len)) };
        let mut models = Models::load(Files { asr, vad })?;
        models.set_threads(threads as usize);
        let lid = if lid.is_empty() {
            None
        } else {
            let mut model = lid::Model::from_bytes(lid)?;
            model.set_vad(vad)?;
            model.set_threads(threads as usize);
            Some(model)
        };
        let mut json = String::from("{\"languages\":[");
        for (i, code) in models.langs().iter().enumerate() {
            if i > 0 {
                json.push(',');
            }
            quote(code, &mut json);
        }
        json.push_str("]}");
        unsafe { *out = Box::into_raw(Box::new(Engine { models, lid })) };
        Ok(json)
    })
}

#[unsafe(no_mangle)]
pub unsafe extern "C" fn so_free(engine: *mut Engine) {
    if !engine.is_null() {
        let engine = unsafe { Box::from_raw(engine) };
        let _ = catch_unwind(AssertUnwindSafe(|| drop(engine)));
    }
}

/// Распознать запись целиком (моно, 16 кГц, [-1, 1]). phrases — подсказки через перевод строки, score — их вес.
/// Успех — {"words": [["слово", начало, конец], …]}, время в секундах.
#[unsafe(no_mangle)]
pub unsafe extern "C" fn so_transcribe(engine: *const Engine, pcm: *const f32, n: usize, lang: *const c_char,
                                       beam: u32, phrases: *const c_char, score: f32) -> *mut c_char {
    reply(|| {
        let engine = unsafe { engine.as_ref() }.ok_or("no engine")?;
        let mut file = Transcription::new(&engine.models, unsafe { text(lang) }, beam as usize)?;
        let phrases: Vec<&str> = unsafe { text(phrases) }.lines().filter(|p| !p.trim().is_empty()).collect();
        file.set_context_phrases(&phrases, score);
        file.push(unsafe { slice(pcm, n) });
        file.finish();
        let mut json = String::from("{\"words\":[");
        let mut first = true;
        for word in file.flatten() {
            if !first {
                json.push(',');
            }
            first = false;
            json.push('[');
            quote(&word.text, &mut json);
            let finite = |v: f32| if v.is_finite() { v } else { 0.0 };
            json.push_str(&format!(",{:.2},{:.2}]", finite(word.start), finite(word.end)));
        }
        json.push_str("]}");
        Ok(json)
    })
}

/// Какой из языков candidates («uk,ru,en») звучит. {"language": "uk", "p": 0.98}; речи нет — {"language": "", "p": 0}.
#[unsafe(no_mangle)]
pub unsafe extern "C" fn so_detect(engine: *const Engine, pcm: *const f32, n: usize,
                                   candidates: *const c_char) -> *mut c_char {
    reply(|| {
        let engine = unsafe { engine.as_ref() }.ok_or("no engine")?;
        let model = engine.lid.as_ref().ok_or("no language model")?;
        let candidates: Vec<&str> = unsafe { text(candidates) }.split(',').collect();
        let (lang, p) = model.detect(unsafe { slice(pcm, n) }, &candidates).unwrap_or_default();
        let mut json = String::from("{\"language\":");
        quote(&lang, &mut json);
        json.push_str(&format!(",\"p\":{:.3}}}", if p.is_finite() { p } else { 0.0 }));
        Ok(json)
    })
}

fn plain(words: &[Word], out: &mut String) {
    let mut line = String::new();
    for word in words {
        if !line.is_empty() && !word.join {
            line.push(' ');
        }
        line.push_str(&word.text);
    }
    quote(&line, out);
}

/// Начать живое распознавание. phrases, score — как в so_transcribe; low_cpu — реже перечитывать начатое предложение.
/// Успех — {} и *out.
#[unsafe(no_mangle)]
pub unsafe extern "C" fn so_live_new(engine: *const Engine, lang: *const c_char, beam: u32, phrases: *const c_char,
                                     score: f32, low_cpu: u32, out: *mut *mut Live) -> *mut c_char {
    reply(|| {
        // SAFETY: Engine живёт дольше Live — это обещает вызывающий (tinyasr.py держит ссылку)
        let engine: &'static Engine = unsafe { engine.as_ref() }.ok_or("no engine")?;
        let started = std::time::Instant::now();
        let options = Options {
            clock: Some(Box::new(move || started.elapsed().as_secs_f64())),
            beam: beam.max(1) as usize,
            low_cpu: low_cpu != 0,
            ..Options::default()
        };
        let mut session = Session::new(&engine.models, unsafe { text(lang) }, options)?;
        let phrases: Vec<&str> = unsafe { text(phrases) }.lines().filter(|p| !p.trim().is_empty()).collect();
        session.set_context_phrases(&phrases, score);
        unsafe { *out = Box::into_raw(Box::new(Live { session })) };
        Ok(String::from("{}"))
    })
}

/// Следующий кусок звука. Ответ — список событий: ["sure", "слова"] — окончательно; ["maybe", "слова", "слова"] —
/// начатое предложение (перечитанное и только что услышанное), заменяет прежнее; ["end", p] — пауза, вероятность, что
/// человек договорил.
#[unsafe(no_mangle)]
pub unsafe extern "C" fn so_live_push(live: *mut Live, pcm: *const f32, n: usize) -> *mut c_char {
    reply(|| {
        let live = unsafe { live.as_mut() }.ok_or("no session")?;
        let mut json = String::from("{\"events\":[");
        for (i, event) in live.session.push(unsafe { slice(pcm, n) }).iter().enumerate() {
            if i > 0 {
                json.push(',');
            }
            match event {
                Event::Commit(words) | Event::Replace(words) => {
                    json.push_str("[\"sure\",");
                    plain(words, &mut json);
                }
                Event::Partial { open, tail } => {
                    json.push_str("[\"maybe\",");
                    plain(open, &mut json);
                    json.push(',');
                    plain(tail, &mut json);
                }
                Event::Eou { p, .. } => json.push_str(&format!("[\"end\",{:.3}", if p.is_finite() { *p } else { 0.0 })),
            }
            json.push(']');
        }
        json.push_str("]}");
        Ok(json)
    })
}

#[unsafe(no_mangle)]
pub unsafe extern "C" fn so_live_free(live: *mut Live) {
    if !live.is_null() {
        let live = unsafe { Box::from_raw(live) };
        let _ = catch_unwind(AssertUnwindSafe(|| drop(live)));
    }
}
