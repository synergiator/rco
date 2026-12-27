//! Optional, side-effect-free scorer. No Git, evidence or solver access.
use pyo3::exceptions::PyValueError;
use pyo3::prelude::*;

fn popcounts(query: &[u8], sample: &[u8]) -> (u64, u64) {
    let (mut both, mut either) = (0, 0);
    for (q, s) in query
        .as_chunks::<8>()
        .0
        .iter()
        .zip(sample.as_chunks::<8>().0)
    {
        let q = u64::from_le_bytes(*q);
        let s = u64::from_le_bytes(*s);
        both += (q & s).count_ones() as u64;
        either += (q | s).count_ones() as u64;
    }
    (both, either)
}

#[pyfunction]
fn posterior(
    queries: &[u8],
    samples: &[u8],
    passed: &[u8],
    width: usize,
) -> PyResult<Vec<(f64, f64)>> {
    if width == 0
        || !width.is_multiple_of(8)
        || !queries.len().is_multiple_of(width)
        || width.checked_mul(passed.len()) != Some(samples.len())
        || passed.iter().any(|&v| v > 1)
    {
        return Err(PyValueError::new_err("invalid packed ranking input"));
    }
    let mut result = Vec::with_capacity(queries.len() / width);
    for query in queries.chunks_exact(width) {
        let (mut alpha, mut beta) = (1.0, 1.0);
        for (sample, label) in samples.chunks_exact(width).zip(passed) {
            let (both, either) = popcounts(query, sample);
            let similarity = both as f64 / either.max(1) as f64;
            let square = similarity * similarity;
            let weight = square * square;
            if *label == 1 {
                alpha += weight;
            } else {
                beta += weight;
            }
        }
        let total = alpha + beta;
        result.push((
            alpha / total,
            (alpha * beta / (total * total * (total + 1.0))).sqrt(),
        ));
    }
    Ok(result)
}

#[pymodule]
fn rco_rank_native(m: &Bound<'_, PyModule>) -> PyResult<()> {
    m.add_function(wrap_pyfunction!(posterior, m)?)?;
    Ok(())
}

#[cfg(test)]
mod tests {
    use super::*;
    #[test]
    fn counts_partial_overlap_across_words() {
        let mut sample = [0; 16];
        sample[0] = 3;
        sample[15] = 1;
        let mut query = [0; 16];
        query[0] = 2;
        query[15] = 3;
        assert_eq!(popcounts(&query, &sample), (2, 4));
    }
}
