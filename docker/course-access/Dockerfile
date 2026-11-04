# syntax=docker/dockerfile:1
# This intentionally small image layer is built on top of an existing course
# image.  The build command supplies deploy_key; it must never be committed.
ARG BASE_IMAGE
FROM ${BASE_IMAGE}

ARG COURSE_REPO_SSH_URL
ARG COURSE_REPO_NAME
ARG COURSE_REPO_BRANCH
ENV COURSE_REPO_SSH_URL=${COURSE_REPO_SSH_URL} \
    COURSE_REPO_NAME=${COURSE_REPO_NAME} \
    COURSE_REPO_BRANCH=${COURSE_REPO_BRANCH} \
    COURSE_ACCESS_KEY=/opt/course-access/deploy_key

COPY --chmod=0644 deploy_key /opt/course-access/deploy_key
COPY --chmod=0755 get-course-repo /usr/local/bin/get-course-repo
