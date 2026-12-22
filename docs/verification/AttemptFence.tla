---------------------------- MODULE AttemptFence ----------------------------
EXTENDS Naturals

VARIABLES status, attempt, leaseOwner, published, publishedAttempt

Workers == {1, 2}
vars == <<status, attempt, leaseOwner, published, publishedAttempt>>

Init == status = "queued" /\ attempt = 0 /\ leaseOwner = 0
        /\ published = FALSE /\ publishedAttempt = 0

Claim(w) == w \in Workers /\ status = "queued" /\ leaseOwner = 0
           /\ status' = "running" /\ attempt' = w /\ leaseOwner' = w
           /\ UNCHANGED <<published, publishedAttempt>>

ExpireLease == status = "running" /\ leaseOwner' = 0
               /\ UNCHANGED <<status, attempt, published, publishedAttempt>>

Reclaim(w) == w \in Workers /\ status = "running" /\ leaseOwner = 0
             /\ leaseOwner' = w /\ attempt' = w
             /\ UNCHANGED <<status, published, publishedAttempt>>

Publish(w) == w \in Workers /\ status = "running" /\ attempt = w /\ leaseOwner = w
             /\ status' = "completed" /\ published' = TRUE /\ publishedAttempt' = w
             /\ UNCHANGED <<attempt, leaseOwner>>

Done == status = "completed" /\ UNCHANGED vars

Next == (\E w \in Workers: Claim(w)) \/ ExpireLease
        \/ (\E w \in Workers: Reclaim(w)) \/ (\E w \in Workers: Publish(w)) \/ Done

Spec == Init /\ [][Next]_vars

InvPublishedAttemptIsCurrent == published => (publishedAttempt = attempt)
InvPublishedTerminal == published => status = "completed"
InvRunningHasAttempt == status = "running" => attempt \in Workers

====
