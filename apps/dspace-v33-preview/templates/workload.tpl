{{- if ne .Release.Namespace "dspace-v33-preview" }}
{{- fail "Dedicated preview namespace required" }}
{{- end }}
{{- if ne .Release.Name "dspace-v33-preview" }}
{{- fail "Dedicated preview Helm release required" }}
{{- end }}
{{- if ne .Values.imageTag (printf "v3.3-%s" .Values.sourceRevision) }}
{{- fail "Preview image tag must bind the exact source revision" }}
{{- end }}
{{- if eq .Values.imageIndexDigest .Values.imageArm64Digest }}
{{- fail "A separate verified ARM64 child manifest is required" }}
{{- end }}
{{- if ne .Values.publicIngress (ne .Values.activationPodUID "") }}
{{- fail "Public preview requires an exact qualified pod UID; private preview must not have one" }}
{{- end }}
apiVersion: v1
kind: ServiceAccount
metadata:
  name: dspace-v33-preview
  namespace: dspace-v33-preview
automountServiceAccountToken: false
---
apiVersion: apps/v1
kind: Deployment
metadata:
  name: dspace-v33-preview
  namespace: dspace-v33-preview
  annotations:
    sugarkube.dev/source-revision: {{ .Values.sourceRevision | quote }}
    sugarkube.dev/image-index-digest: {{ .Values.imageIndexDigest | quote }}
  labels:
    app.kubernetes.io/name: dspace-v33-preview
    app.kubernetes.io/instance: dspace-v33-preview
    dspace.dev/environment: preview
spec:
  replicas: 1
  strategy:
    type: Recreate
  revisionHistoryLimit: 2
  selector:
    matchLabels:
      app.kubernetes.io/name: dspace-v33-preview
      app.kubernetes.io/instance: dspace-v33-preview
      dspace.dev/environment: preview
  template:
    metadata:
      labels:
        app.kubernetes.io/name: dspace-v33-preview
        app.kubernetes.io/instance: dspace-v33-preview
        dspace.dev/environment: preview
    spec:
      serviceAccountName: dspace-v33-preview
      automountServiceAccountToken: false
      enableServiceLinks: false
      nodeSelector:
        kubernetes.io/arch: arm64
        kubernetes.io/os: linux
      securityContext:
        runAsNonRoot: true
        runAsUser: 1000
        runAsGroup: 1000
        fsGroup: 1000
        seccompProfile:
          type: RuntimeDefault
      containers:
        - name: dspace-preview
          image: {{ printf "ghcr.io/democratizedspace/dspace-preview:%s@%s" .Values.imageTag .Values.imageArm64Digest | quote }}
          imagePullPolicy: Always
          ports:
            - name: http
              containerPort: 8080
              protocol: TCP
          env:
            - name: PORT
              value: "8080"
            - name: DSPACE_ENV
              value: preview
            - name: DSPACE_VERSION
              value: {{ .Values.buildVersion | quote }}
            - name: METRICS_ENABLED
              value: "false"
          securityContext:
            allowPrivilegeEscalation: false
            readOnlyRootFilesystem: true
            capabilities:
              drop: [ALL]
          resources:
            requests:
              cpu: 500m
              memory: 768Mi
              ephemeral-storage: 32Mi
            limits:
              cpu: "1"
              memory: 1536Mi
              ephemeral-storage: 128Mi
          readinessProbe:
            httpGet:
              path: /healthz
              port: http
            initialDelaySeconds: 10
            periodSeconds: 10
            timeoutSeconds: 2
            failureThreshold: 3
          livenessProbe:
            httpGet:
              path: /livez
              port: http
            initialDelaySeconds: 20
            periodSeconds: 20
            timeoutSeconds: 2
            failureThreshold: 3
          volumeMounts:
            - name: tmp
              mountPath: /tmp
      volumes:
        - name: tmp
          emptyDir:
            sizeLimit: 32Mi
---
apiVersion: v1
kind: Service
metadata:
  name: dspace-v33-preview
  namespace: dspace-v33-preview
  labels:
    app.kubernetes.io/name: dspace-v33-preview
    app.kubernetes.io/instance: dspace-v33-preview
    dspace.dev/environment: preview
spec:
  type: ClusterIP
  selector:
    app.kubernetes.io/name: dspace-v33-preview
    app.kubernetes.io/instance: dspace-v33-preview
    dspace.dev/environment: preview
  ports:
    - name: http
      port: 8080
      targetPort: http
      protocol: TCP
{{- if .Values.publicIngress }}
---
# Never reuse private Service EndpointSlices for public traffic. The
# UID-qualified Service's name and selector both bind the tested pod.
apiVersion: v1
kind: Service
metadata:
  name: {{ printf "dspace-v33-preview-pub-%s" .Values.activationPodUID | quote }}
  namespace: dspace-v33-preview
  labels:
    dspace.dev/environment: preview
spec:
  type: ClusterIP
  selector:
    app.kubernetes.io/name: dspace-v33-preview
    app.kubernetes.io/instance: dspace-v33-preview
    dspace.dev/environment: preview
    dspace.dev/qualified-pod-uid: {{ .Values.activationPodUID | quote }}
  ports:
    - name: http
      port: 8080
      targetPort: http
      protocol: TCP
---
# External DNS may observe this object. Activate only after separate approval.
apiVersion: networking.k8s.io/v1
kind: Ingress
metadata:
  name: dspace-v33-preview
  namespace: dspace-v33-preview
  labels:
    dspace.dev/environment: preview
spec:
  ingressClassName: traefik
  rules:
    - host: v3-3-staging.democratized.space
      http:
        paths:
          - path: /
            pathType: Prefix
            backend:
              service:
                name: {{ printf "dspace-v33-preview-pub-%s" .Values.activationPodUID | quote }}
                port:
                  number: 8080
{{- end }}
