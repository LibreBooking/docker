# Librebooking

> [!WARNING]
> **Security: upgrade immediately to librebooking images published on
> 2026.12.03 or later.**


> [!IMPORTANT]
> Please switch to the `nightly` image tag if you are tracking the 
> on-going development branch of librebooking. The `develop` image tag
> will be dropped in a near future.

[![Docker pulls](https://img.shields.io/docker/pulls/librebooking/librebooking)](https://github.com/LibreBooking/docker)

## Table of contents

1. [About librebooking](#about-librebooking)
1. [This project goal](#project-goal)
1. [Get or build the docker image](BUILD.md)
1. [Run the docker container](RUN.md)
1. [Set the application up](SETUP.md)


## About Librebooking
[Librebooking](https://github.com/Librebooking/librebooking) is a simple powerful
scheduling solution for any organization, forked from
[Booked](https://www.bookedscheduler.com/).

## Project goal

This project implements the librebooking web application as a container image.

The image contains the apache web server and the librebooking application files.
It needs to be linked to a MariaDB database container.
