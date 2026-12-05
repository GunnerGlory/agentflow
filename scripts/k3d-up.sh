#!/usr/bin/env bash
# Spin up a throwaway k3s cluster in Docker with an ingress on localhost:8080.
set -euo pipefail
NAME=${1:-agentflow}
k3d cluster create "$NAME" --agents 2 -p "8080:80@loadbalancer" --wait
kubectl config use-context "k3d-$NAME"
# metrics-server ships with k3s, so HPA works out of the box.
kubectl get nodes
