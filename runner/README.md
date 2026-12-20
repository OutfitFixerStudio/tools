# runner: encrypted batch jobs on GitHub-hosted runners

`.github/workflows/run.yml` runs jobs whose code and data must stay private, on free public-repo runners.

- Everything a job needs is uploaded as [age](https://github.com/FiloSottile/age)-encrypted release assets.
- The workflow installs a sha256-pinned age v1.4.0 (post-quantum keys), decrypts the assets on the runner and calls
  the job's own `run.sh IN OUT SLOT SLOTS`.
- It uploads the job's OUT dir as an artifact encrypted to the owner's key.
- Public logs show only sizes, exit codes and timings.

Setup once: `runner/scripts/setup-keys.sh OWNER/REPO`. This makes two age key pairs, the secret `AGE_IDENTITY` and
the variable `RESULT_RECIPIENT`.

Each run:

1. Encrypt `job.tar` and other assets to `runner.pub`.
2. `gh release create TAG -R OWNER/REPO --title TAG --notes '' *.age`
3. `gh workflow run run.yml -R OWNER/REPO -f tag=TAG -f slots=2`
4. `runner/scripts/fetch-results.sh OWNER/REPO RUN_ID DEST`, then decrypt with `home.key`.

Our builds use it with `build-dist/ghjob/run.sh`: one container per runner, no network, seed + queue + worker
loopback.
