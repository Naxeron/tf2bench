.PHONY: test doctor smoke clean

test:
	python3 -m unittest discover -s tests -v

doctor:
	python3 -m tf2bench doctor

smoke:
	python3 -m tf2bench run --mute --passes 1

clean:
	rm -rf build dist *.egg-info
