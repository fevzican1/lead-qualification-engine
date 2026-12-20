// White-label manifest schemas (CUE).
// Semantic policy is enforced by OPA manifest.rego (data.whitelabel.manifest.allow=true).
package whitelabel

manifest: {
apiVersion: string
kind:       string
metadata: {
name:        string
namespace?:  string
labels?:     [string]: string
annotations?: [string]: string
}
spec?: {...}
}

pod: {
apiVersion: "v1"
kind:       "Pod"
metadata: {
name:    string
labels?: [string]: string
}
spec: {
containers: [...{
name:             string
image:            string
imagePullPolicy?: "Always" | "IfNotPresent" | "Never"
resources: {
limits: {
cpu:    string
memory: string
}
requests?: {
cpu:    string
memory: string
}
}
securityContext?: {
runAsNonRoot?:           bool
privileged?:             bool
readOnlyRootFilesystem?: bool
}
livenessProbe?:  {...}
readinessProbe?: {...}
ports?: [...{
containerPort: int
protocol?:     "TCP" | "UDP"
name?:         string
}]
}]
restartPolicy?: "Always" | "OnFailure" | "Never"
}
}

networkPolicy: {
apiVersion: "v1" | "networking.k8s.io/v1"
kind:       "NetworkPolicy"
metadata: {
name:      string
namespace?: string
}
spec: {
podSelector: {
matchLabels: [string]: string
}
}
}
