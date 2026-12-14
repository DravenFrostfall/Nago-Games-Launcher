# NAGO performance baseline

14 December 2026 on develop at 282db8c with the exception handling and persistence changes in the working tree. The [raw measurements](../benchmarks/baseline.json) include the source digest. See the [benchmark guide](../benchmarks/README.md) for reproduction and comparison commands.

**The library rebuild is the clearest scaling cost.** With 500 games the warm rebuild took 1.94 seconds, about 70% of the 2.77 seconds to readiness. Resident memory rose from 86 MiB at 50 games to 233 MiB at 500. Profile card construction and layout before redesigning the grid.

Opening Edit took 351–441 ms across case medians. Reopening it still cost 341–407 ms. Settings took 287–373 ms to construct at startup and 71–85 ms to open afterward. Profile Edit and Settings construction separately.

The umu and Wine figures cover Python preparation only. The next step for slow real launches is to time process spawn, runtime checks, prefix setup and the first game window on the owner's machine. The two paths run in a fixed order and share caches, so these results cannot rank the runners.

## Conditions and interpretation

Intel Xeon Platinum 8573C, four CPU equivalents and 32 GiB cgroup limit, Linux 6.18.64 x86-64, Python 3.12.14, Qt and PyQt 6.12.1, Pillow 13.0.0. Offscreen Qt at 100% scale. Each row shows five samples as median ± median absolute deviation, rounded. Times in milliseconds, memory in MiB. Zero spread after rounding can hide small changes.

Each pair starts a new process twice with the same seeded profile. Cold means the first use of that profile. Warm can reuse font and thumbnail caches. Operating system caches were left intact. The original one-off timings in the master plan used different conditions and cannot establish a regression.

Frame, ready and settled are cumulative. Ready includes cards and deferred Settings construction. Settled also waits for thumbnail generation. The 50-cover case uses generated JPEGs. Warm rebuilds read cached images synchronously while cold rebuilds queue work, so compare settled times too. Plain controls also warm up significantly. The full startup difference cannot be attributed to artwork.

## Startup and library

| Library | Frame | Rebuild | Ready | Settled | RSS | Peak |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| 50 cold | 857 ± 112 | 185 ± 16 | 1423 ± 47 | 1438 ± 45 | 86 ± 0 | 107 ± 0 |
| 50 warm | 396 ± 31 | 166 ± 5 | 928 ± 62 | 941 ± 62 | 86 ± 0 | 106 ± 0 |
| 250 cold | 932 ± 46 | 1082 ± 193 | 2447 ± 295 | 2461 ± 294 | 151 ± 0 | 172 ± 0 |
| 250 warm | 389 ± 40 | 967 ± 56 | 1797 ± 76 | 1812 ± 83 | 151 ± 0 | 172 ± 0 |
| 500 cold | 821 ± 29 | 2103 ± 136 | 3392 ± 259 | 3421 ± 262 | 233 ± 0 | 254 ± 0 |
| 500 warm | 429 ± 19 | 1943 ± 216 | 2767 ± 228 | 2791 ± 238 | 233 ± 0 | 254 ± 0 |
| 50 covers cold | 865 ± 23 | 182 ± 17 | 1491 ± 49 | 1520 ± 93 | 97 ± 0 | 113 ± 0 |
| 50 covers warm | 436 ± 74 | 232 ± 32 | 1055 ± 97 | 1072 ± 101 | 85 ± 0 | 110 ± 0 |

## Dialogs

| Library | Build | Settings | Again | Add | Again | Edit | Again |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| 50 cold | 290 ± 13 | 71 ± 3 | 76 ± 5 | 163 ± 7 | 155 ± 10 | 379 ± 25 | 353 ± 21 |
| 50 warm | 287 ± 20 | 73 ± 6 | 71 ± 2 | 146 ± 10 | 133 ± 11 | 351 ± 11 | 341 ± 16 |
| 250 cold | 303 ± 19 | 73 ± 2 | 74 ± 6 | 161 ± 21 | 158 ± 17 | 380 ± 13 | 362 ± 15 |
| 250 warm | 325 ± 18 | 82 ± 8 | 91 ± 8 | 182 ± 7 | 148 ± 16 | 408 ± 39 | 407 ± 53 |
| 500 cold | 354 ± 43 | 85 ± 8 | 86 ± 9 | 182 ± 9 | 166 ± 20 | 441 ± 29 | 392 ± 5 |
| 500 warm | 295 ± 9 | 73 ± 2 | 76 ± 2 | 166 ± 9 | 140 ± 6 | 370 ± 21 | 346 ± 8 |
| 50 covers cold | 373 ± 8 | 75 ± 3 | 71 ± 1 | 152 ± 14 | 142 ± 12 | 375 ± 10 | 374 ± 25 |
| 50 covers warm | 355 ± 70 | 81 ± 6 | 73 ± 2 | 178 ± 18 | 137 ± 6 | 410 ± 25 | 366 ± 12 |

## Launch preparation

| Library | umu | umu again | Wine | Wine again |
| --- | ---: | ---: | ---: | ---: |
| 50 cold | 4.69 ± 0.84 | 0.79 ± 0.09 | 1.08 ± 0.23 | 0.30 ± 0.01 |
| 50 warm | 0.76 ± 0.02 | 0.86 ± 0.09 | 0.37 ± 0.07 | 0.31 ± 0.03 |
| 250 cold | 6.13 ± 0.89 | 0.75 ± 0.08 | 1.13 ± 0.06 | 0.28 ± 0.02 |
| 250 warm | 1.03 ± 0.16 | 0.98 ± 0.25 | 0.34 ± 0.04 | 0.35 ± 0.05 |
| 500 cold | 5.81 ± 1.42 | 1.07 ± 0.49 | 1.29 ± 0.35 | 0.37 ± 0.08 |
| 500 warm | 0.81 ± 0.02 | 0.71 ± 0.04 | 0.33 ± 0.04 | 0.26 ± 0.01 |
| 50 covers cold | 4.36 ± 0.12 | 0.69 ± 0.02 | 0.90 ± 0.05 | 0.32 ± 0.06 |
| 50 covers warm | 1.01 ± 0.27 | 1.01 ± 0.32 | 0.35 ± 0.04 | 0.37 ± 0.11 |
