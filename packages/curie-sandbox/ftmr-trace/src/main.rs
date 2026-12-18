//! Line-oriented bridge from `curie-tmr-chaos conform` to the `libkernel-ftmr`
//! voters merged into moss-kernel. Each stdin line is one case; each stdout
//! line is the voter's answer. `_` stands for a missing (`None`) value.
//!
//! ```text
//! majority A B C      -> value | _            exact::majority over all channels
//! median3 A B C       -> value                inexact::median3
//! midpoint A B        -> value                inexact::midpoint (floor)
//! om1 D R1 R2 DEF     -> value                consensus::om1_decide
//! seq A,B,C A,B,C ... -> v|FS v|FS ... mode   exact::vote on one QuorumState (STRICT)
//! ```

use std::io::{self, BufRead, Write};

use libkernel_ftmr::channel::ChannelSet;
use libkernel_ftmr::consensus::om1_decide;
use libkernel_ftmr::exact::{self, ExactVote};
use libkernel_ftmr::inexact::{median3, midpoint};
use libkernel_ftmr::quorum::{DegradationPolicy, QuorumMode, QuorumState};

fn opt(tok: &str) -> Result<Option<i64>, String> {
    if tok == "_" {
        Ok(None)
    } else {
        tok.parse()
            .map(Some)
            .map_err(|e| format!("bad integer {tok:?}: {e}"))
    }
}

fn int(tok: &str) -> Result<i64, String> {
    opt(tok)?.ok_or_else(|| "value required".into())
}

fn show(v: Option<i64>) -> String {
    v.map_or_else(|| "_".into(), |v| v.to_string())
}

fn frame(tok: &str) -> Result<[Option<i64>; 3], String> {
    let parts: Vec<_> = tok.split(',').map(opt).collect::<Result<_, _>>()?;
    parts
        .try_into()
        .map_err(|_| format!("frame {tok:?} needs three channels"))
}

fn mode_name(m: QuorumMode) -> &'static str {
    match m {
        QuorumMode::TwoOutOfThree => "2oo3",
        QuorumMode::TwoOutOfTwo => "2oo2",
        QuorumMode::OneOutOfOne => "1oo1",
        QuorumMode::FailSafe => "failsafe",
    }
}

fn eval(line: &str) -> Result<String, String> {
    let toks: Vec<&str> = line.split_whitespace().collect();
    match toks.as_slice() {
        ["majority", a, b, c] => {
            let outputs = [opt(a)?, opt(b)?, opt(c)?];
            Ok(show(exact::majority(ChannelSet::ALL, &outputs)))
        }
        ["median3", a, b, c] => Ok(median3(int(a)?, int(b)?, int(c)?).to_string()),
        ["midpoint", a, b] => Ok(midpoint(int(a)?, int(b)?).to_string()),
        ["om1", d, r1, r2, def] => {
            Ok(om1_decide(opt(d)?, [opt(r1)?, opt(r2)?], int(def)?).to_string())
        }
        ["seq", frames @ ..] if !frames.is_empty() => {
            let mut q =
                QuorumState::new(DegradationPolicy::STRICT).map_err(|e| format!("{e:?}"))?;
            let mut out = Vec::with_capacity(frames.len() + 1);
            for f in frames {
                out.push(match exact::vote(&mut q, frame(f)?) {
                    ExactVote::Agreed { value, .. } => value.to_string(),
                    ExactVote::FailSafe => "FS".into(),
                });
            }
            out.push(mode_name(q.mode()).into());
            Ok(out.join(" "))
        }
        _ => Err(format!("unknown case {line:?}")),
    }
}

fn main() {
    let stdin = io::stdin();
    let mut stdout = io::stdout().lock();
    for line in stdin.lock().lines() {
        let line = line.expect("stdin");
        if line.trim().is_empty() {
            continue;
        }
        match eval(&line) {
            Ok(ans) => writeln!(stdout, "{ans}").expect("stdout"),
            Err(e) => {
                eprintln!("ftmr-trace: {e}");
                std::process::exit(2);
            }
        }
    }
}
