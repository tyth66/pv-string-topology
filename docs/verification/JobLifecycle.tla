---------------------------- MODULE JobLifecycle ----------------------------
EXTENDS Naturals

VARIABLES status, attempt, cleanupPending, inputs, objects

vars == <<status, attempt, cleanupPending, inputs, objects>>
Terminal == {"completed", "incomplete", "failed", "cancelled"}

Init == status = "new" /\ attempt = FALSE /\ cleanupPending = FALSE
        /\ inputs = FALSE /\ objects = FALSE

Create == status = "new" /\ status' = "queued" /\ inputs' = TRUE /\ objects' = TRUE
          /\ UNCHANGED <<attempt, cleanupPending>>

Claim == status = "queued" /\ attempt = FALSE /\ status' = "running" /\ attempt' = TRUE
         /\ UNCHANGED <<cleanupPending, inputs, objects>>

AbortEnqueue == status = "queued" /\ attempt = FALSE /\ status' = "failed"
                /\ cleanupPending' = TRUE /\ UNCHANGED <<attempt, inputs, objects>>

AbortUnclaimed == status = "queued" /\ attempt = FALSE /\ status' = "failed"
                  /\ cleanupPending' = TRUE /\ UNCHANGED <<attempt, inputs, objects>>

Finish == status = "running" /\ status' \in Terminal /\ cleanupPending' = TRUE
          /\ UNCHANGED <<attempt, inputs, objects>>

CancelUnclaimed == status = "queued" /\ attempt = FALSE /\ status' = "cancelled"
                  /\ cleanupPending' = TRUE /\ UNCHANGED <<attempt, inputs, objects>>

CancelClaimed == status = "running" /\ status' = "cancelled" /\ attempt' = FALSE
                /\ cleanupPending' = TRUE /\ UNCHANGED <<inputs, objects>>

PartialDelete == status \in Terminal /\ cleanupPending /\ objects /\ inputs
                /\ objects' = FALSE /\ UNCHANGED <<status, attempt, cleanupPending, inputs>>

SweepClean == status \in Terminal /\ cleanupPending /\ inputs
              /\ cleanupPending' = FALSE /\ inputs' = FALSE /\ objects' = FALSE
              /\ UNCHANGED <<status, attempt>>

SweepRetry == status \in Terminal /\ cleanupPending /\ UNCHANGED vars

Done == status \in Terminal /\ ~cleanupPending /\ ~inputs /\ ~objects /\ UNCHANGED vars

Next == Create \/ Claim \/ AbortEnqueue \/ AbortUnclaimed \/ Finish
        \/ CancelUnclaimed \/ CancelClaimed \/ PartialDelete \/ SweepClean \/ SweepRetry \/ Done

Spec == Init /\ [][Next]_vars

SpecLive == Spec /\ WF_vars(SweepClean)

TerminalCleanupEventually == [](status \in Terminal => <>(~cleanupPending))

InvRunningRetainsInputs == status = "running" => (inputs /\ objects /\ ~cleanupPending)
InvObjectsNeedRegistration == objects => inputs
InvActiveJobsRetainInputs == (status \in {"queued", "running"}) => (inputs /\ objects /\ ~cleanupPending)
InvTerminalClean == (status \in Terminal /\ ~cleanupPending) => (~inputs /\ ~objects)

====
