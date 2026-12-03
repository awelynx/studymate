def main(argv=None):
    from perception.managed import prepare_child

    prepare_child()
    from perception.tracker import main as track

    return track(argv)


if __name__ == "__main__":
    main()
