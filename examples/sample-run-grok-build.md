# Advise on moving public CI to a self-hosted runner

Status: done
Id: t-20261210-88ff6d
Owner: grok
Review: blind
Created: 2026-12-10T05:51:27+00:00
Rounds: 1

## Ask

Should I move my side project's CI from GitHub Actions to a self-hosted runner? It runs about 40 builds a month and the repo is public.

## Acceptance

- States a clear yes, no, or conditional recommendation on switching.
- Compares cost at about 40 builds a month with GitHub Actions pricing for public repositories.
- Explains the security risk of self-hosted runners on a public repo, including workflows from fork pull requests.
- Covers the maintenance and uptime burden of running a self-hosted runner.

## Work log

### 2026-12-10 05:51 grok (triage)

Owner: grok. Review: blind (Go/no-go on CI hosting affects cost and security: a self-hosted runner on a public repo can be abused by untrusted pull requests.). Cost $0.0000.

### 2026-12-10 05:52 grok (blind take, written before the lead answered)

No. Do not move this side project's CI to a self-hosted runner. Stay on GitHub Actions. At about 40 builds a month, a public repo's GitHub-hosted minutes are free (from memory of GitHub's public-repo pricing, which may have changed), so self-hosting saves nothing and adds security risk plus upkeep. Skipping the move is the better option.

- Public repositories use GitHub-hosted Actions at no minute charge (from memory; confirm it still holds). Forty builds a month creates no bill that self-hosting would remove.
- A self-hosted runner on a public repo can execute workflows from fork pull requests. Untrusted code then runs on a persistent machine with access to your files, network, and later jobs, unlike a fresh GitHub-hosted VM.
- You would own uptime, OS and runner updates, disk, and failure recovery for a side project. Hosted runners already cover that.
- This volume is far too low to trade a free hosted service for a machine you must keep online.

Could be wrong because: Wrong if these builds need something GitHub-hosted runners cannot provide, such as a GPU, an unusual OS, or memory, disk, or job length beyond hosted limits, or if public-repo Actions minutes are no longer free. Only then would a locked, ephemeral runner that never accepts fork pull-request workflows be worth considering.

### 2026-12-10 05:53 grok (lead, round 1)

I'll check GitHub's current Actions pricing and the public-repo self-hosted runner guidance so the recommendation matches today's policy.

**No. Keep this side project on GitHub-hosted Actions.**

**Cost.** About 40 builds a month on a public repo does not pay for a machine you run yourself. From memory (this may have changed): standard GitHub-hosted runners are free for public repositories, and GitHub does not bill minutes on self-hosted runners either — you pay for the computer. At a rough 10 minutes each, 40 builds are about 400 minutes a month, which is $0 on those public standard runners. An always-on runner still costs power or a VPS, often several dollars a month, plus your time. The same “no” holds if public minutes are metered: that volume is only a few dollars of Linux time, which is less than owning the box.

**Security.** A self-hosted runner is a persistent machine on your network. On a public repo, anyone can open a pull request from a fork, and the workflow checks out that untrusted code and runs the build and tests on the runner. From memory, GitHub’s own guidance is to use self-hosted runners only with private repositories for this reason. A hosted job is thrown away with the VM. A self-hosted job can read the machine, install a backdoor, and wait for a later trusted build (a push to your default branch) that has secrets, then take those secrets, the runner credentials, or the rest of your network. Fork jobs often have no repo secrets on the `pull_request` event; persistence is what makes the next trusted job unsafe. First-time or outside-collaborator approval only helps if you review the diff before you approve. A `pull_request_target` workflow is worse, because it runs with the base repo’s secrets while it can still check out the fork.

**Maintenance and uptime.** You would own runner-agent upgrades (old agents stop taking jobs), OS patches, and disk filling with work directories and images. The machine has to be awake and online whenever CI should run. If it sleeps, crashes, or drops off the network, checks simply do not run, and you are the one who fixes that. At 40 builds a month that is ongoing ops for a side project, with no GitHub bill to offset.

I could not open GitHub’s current Actions pricing or self-hosted runner security docs in this session, so the free public standard-runner policy and the “private repositories only” warning are from memory and may have changed. Job length and whether you use larger or macOS runners (those can be billed) are unknown; neither changes the recommendation.

### 2026-12-10 05:53 grok-relay

Left the opening line out of the answer: I'll check GitHub's current Actions pricing and the public-repo self-hosted runner guidance so the recommendation matches today's policy.

### 2026-12-10 05:54 grok (review)

Verdict: approve. Lead meets every acceptance check with a clear no. Cost stays favorable to GitHub-hosted Actions whether public minutes are free or metered at this volume; fork pull-request workflows on a persistent runner are explained, including later-job secret theft and pull_request_target; maintenance and uptime are covered. Memory limits are disclosed rather than presented as a source check. The hardware-need caveat from the earlier answer is not material given the stated facts.
- Agree: Clear no: keep this side project on GitHub-hosted Actions.
- Agree: At about 40 builds a month, public hosted CI is free or only a few dollars of Linux time, while a self-hosted machine costs power or a VPS plus time.
- Agree: Fork pull-request workflows can run untrusted code on a persistent runner and poison later trusted jobs, secrets, and the network; pull_request_target is worse, and first-time approval only helps if the diff is actually reviewed.
- Agree: The owner would handle runner-agent upgrades, OS patches, disk, and uptime, which is ongoing ops with no GitHub bill to offset.
- Agree: Pricing and the private-repo guidance are labeled as memory and may have changed, rather than claimed as a source that was checked.

## Result

**No. Keep this side project on GitHub-hosted Actions.**

**Cost.** About 40 builds a month on a public repo does not pay for a machine you run yourself. From memory (this may have changed): standard GitHub-hosted runners are free for public repositories, and GitHub does not bill minutes on self-hosted runners either — you pay for the computer. At a rough 10 minutes each, 40 builds are about 400 minutes a month, which is $0 on those public standard runners. An always-on runner still costs power or a VPS, often several dollars a month, plus your time. The same “no” holds if public minutes are metered: that volume is only a few dollars of Linux time, which is less than owning the box.

**Security.** A self-hosted runner is a persistent machine on your network. On a public repo, anyone can open a pull request from a fork, and the workflow checks out that untrusted code and runs the build and tests on the runner. From memory, GitHub’s own guidance is to use self-hosted runners only with private repositories for this reason. A hosted job is thrown away with the VM. A self-hosted job can read the machine, install a backdoor, and wait for a later trusted build (a push to your default branch) that has secrets, then take those secrets, the runner credentials, or the rest of your network. Fork jobs often have no repo secrets on the `pull_request` event; persistence is what makes the next trusted job unsafe. First-time or outside-collaborator approval only helps if you review the diff before you approve. A `pull_request_target` workflow is worse, because it runs with the base repo’s secrets while it can still check out the fork.

**Maintenance and uptime.** You would own runner-agent upgrades (old agents stop taking jobs), OS patches, and disk filling with work directories and images. The machine has to be awake and online whenever CI should run. If it sleeps, crashes, or drops off the network, checks simply do not run, and you are the one who fixes that. At 40 builds a month that is ongoing ops for a side project, with no GitHub bill to offset.

I could not open GitHub’s current Actions pricing or self-hosted runner security docs in this session, so the free public standard-runner policy and the “private repositories only” warning are from memory and may have changed. Job length and whether you use larger or macOS runners (those can be billed) are unknown; neither changes the recommendation.
