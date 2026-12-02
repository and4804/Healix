\# Kubernetes Pod Failure Troubleshooting



\## CrashLoopBackOff

\- Meaning: A container repeatedly starts and exits unsuccessfully.

\- Evidence: Pod status CrashLoopBackOff, repeated restart count,  previous container logs.

\- Investigation:

&#x20; 1. Inspect previous container logs.

&#x20; 2. Check container exit code and termination reason.

&#x20; 3. Inspect startup commands and application configuration.

&#x20; 4. Check dependencies such as databases and APIs.

\- Possible remediation: Correct the startup error, configuration, or dependency issue.

\- Caution: Do not restart repeatedly without identifying the cause.



\## ImagePullBackOff

\- Meaning: Kubernetes cannot pull the container image.

\- Evidence: ImagePullBackOff or ErrImagePull, image-related events.

\- Investigation:

&#x20; 1. Verify image name and tag.

&#x20; 2. Check registry availability.

&#x20; 3. Verify image pull credentials.

&#x20; 4. Inspect pod events.

\- Possible remediation: Correct the image reference or registry credentials.



\## OOMKilled

\- Meaning: A container exceeded its permitted memory limit.

\- Evidence: Container termination reason OOMKilled, exit code 137, restart count.

\- Investigation:

&#x20; 1. Inspect memory limits and requests.

&#x20; 2. Review application logs.

&#x20; 3. Check memory consumption and workload behavior.

&#x20; 4. Identify memory leaks or excessive allocations.

\- Possible remediation: Optimize memory usage or adjust the memory limit after resource analysis.

\- Caution: Increasing memory limits without checking node capacity may cause scheduling problems.



\## NotReady Pods

\- Meaning: A container is running but has not passed its readiness checks.

\- Evidence: Pod Ready condition False, readiness probe failures.

\- Investigation:

&#x20; 1. Inspect readiness probe configuration.

&#x20; 2. Verify application listening port and endpoint.

&#x20; 3. Check application startup time.

&#x20; 4. Inspect application logs.

\- Possible remediation: Correct the probe configuration or application readiness behavior.

