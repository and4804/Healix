# Kubernetes Pod Failure Troubleshooting

## CrashLoopBackOff
- Meaning: A container repeatedly starts and exits unsuccessfully; Kubernetes backs off between restarts.
- Evidence: Pod status CrashLoopBackOff, rising restart count, non-zero exit code, errors in previous-container logs.
- Investigation:
  1. Read the previous container's logs (`kubectl logs --previous`); the current container has often just restarted.
  2. Check the exit code and termination reason (exit 1 = app error, 137 = killed/OOM, 143 = SIGTERM).
  3. Compare the current revision with the previous one: did the crashes start right after a rollout?
  4. Check the startup command, environment variables, and dependencies such as databases and APIs.
- Typical causes: bad release, missing or wrong environment variable, unreachable dependency, startup exception.
- Remediation: If the crash began with the latest rollout, rolling back to the previous revision is the usual fix. If the cause is not established, escalate to a human instead of restarting repeatedly.
- Caution: Restarting a crash-looping pod does not fix a deterministic startup error.

## ImagePullBackOff / ErrImagePull
- Meaning: Kubernetes cannot pull the container image.
- Evidence: Pod status ImagePullBackOff or ErrImagePull; events such as "manifest unknown", "not found", "pull access denied".
- Investigation:
  1. Verify the image name and tag in the deployment spec.
  2. "not found" / "manifest unknown" means the tag does not exist; "unauthorized" means missing or wrong pull credentials.
  3. Check whether the registry is reachable from the node.
- Typical causes: typo in the tag, image never pushed, missing imagePullSecret.
- Remediation: Roll back to the last revision whose image pulled successfully, or correct the image reference.

## OOMKilled
- Meaning: A container exceeded its memory limit and was killed by the kernel.
- Evidence: Last termination reason OOMKilled, exit code 137, restarts that repeat after the app has been running for a while.
- Investigation:
  1. Check the container's memory limit and request.
  2. Compare observed memory use (metrics-server) with the limit.
  3. Look for a leak: memory growing steadily until the kill.
- Typical causes: limit set too low for the workload, memory leak, traffic spike.
- Remediation: Raise the memory limit in a bounded step (HEALIX doubles it, capped by its configured ceiling). If memory keeps growing after the increase, it is a leak and needs a code fix.
- Caution: Raising limits without checking node capacity can make pods unschedulable.

## Unschedulable / Pending Pods
- Meaning: The scheduler cannot place the pod on any node.
- Evidence: Pod phase Pending, event FailedScheduling such as "Insufficient cpu", "Insufficient memory", "node(s) had untolerated taint", "didn't match node selector".
- Investigation:
  1. Read the FailedScheduling event; it states which constraint failed.
  2. Compare the pod's resource requests with node allocatable capacity.
  3. Check nodeSelector, affinity, taints and tolerations, and namespace quotas.
- Remediation: Lower the requests, fix the selector or toleration, or add capacity. These are not safe to automate blindly: escalate to a human.

## Config errors (CreateContainerConfigError)
- Meaning: The container cannot be created because a referenced ConfigMap, Secret, or key does not exist.
- Evidence: Pod status CreateContainerConfigError; event "configmap ... not found" or "couldn't find key ...".
- Investigation:
  1. Identify which object and key the pod references.
  2. Check that the object exists in the same namespace and that the key name matches exactly.
  3. Check whether a recent release changed the reference.
- Remediation: Create or correct the missing object, or roll back the release that introduced the reference. Never print Secret values while investigating.

## NotReady Pods (readiness probe failing)
- Meaning: A container is running but has not passed its readiness checks, so it receives no traffic.
- Evidence: Pod Ready condition False; events "Readiness probe failed"; Service has no endpoints.
- Investigation:
  1. Inspect the readiness probe path, port, and timeouts.
  2. Verify the app actually listens on the probed port and responds on that path.
  3. Check startup time against initialDelaySeconds.
  4. Check whether an upstream dependency the app needs is down.
- Remediation: Correct the probe or the app's readiness behavior. If a dependency is down, the fix is in the dependency, not in this pod.

## Stuck rollout (ProgressDeadlineExceeded)
- Meaning: A Deployment rollout did not become available within its progress deadline.
- Evidence: Deployment condition Progressing=False with reason ProgressDeadlineExceeded; new ReplicaSet pods not Ready while old ones remain.
- Investigation:
  1. Inspect the new ReplicaSet's pods; the underlying failure is usually one of the above (image pull, crash, probe, scheduling).
  2. Compare revisions to see what changed.
- Remediation: Fix the underlying pod failure, or roll back to the previous revision.

## High restart count
- Meaning: A container has restarted several times without a clear single cause.
- Investigation: Check the last termination reason and exit code, then follow the matching section (OOMKilled, CrashLoopBackOff).
- Caution: Old restarts that stopped are not an active incident; look at whether the count is still climbing.
