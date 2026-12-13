RELEASE_TYPE: patch

This patch improves the performance of integer draws over ranges wider than `i128`, such as a frontend's unbounded `integers()` clamped to `[-2**128, 2**128]`. The sampler built its "diffuse" pool of candidates (up to 256 big-integer powers of two, sorted and deduplicated) on every draw, although that category is selected only a small fraction of the time; it is now built only when selected, as the "interesting" pool already was. In a release build such a draw goes from about 3.5 microseconds to about 0.9, and generates exactly the same values from the same seed.
